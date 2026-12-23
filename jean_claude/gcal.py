"""Google Calendar CLI - list, create, and search events."""

from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timedelta
from urllib.parse import unquote

import click
import dateparser
from googleapiclient.errors import HttpError

from .auth import build_service
from .errors import ErrorHandlingGroup
from .logging import JeanClaudeError, get_logger
from .pagination import paginated_output
from .timezone import LOCAL_TZ, TIMEZONE

logger = get_logger(__name__)


class CalendarErrorHandlingGroup(ErrorHandlingGroup):
    """Error handling with calendar-specific context for 404s."""

    def _http_error_message(self, e: HttpError) -> str:
        """Add calendar-specific context to 404 errors."""
        if e.resp.status == 404:
            url = e.uri if hasattr(e, "uri") else ""
            if url:
                # Calendar events: /calendars/CAL_ID/events/EVENT_ID
                if match := re.search(r"/calendars/([^/]+)/events/([^/?]+)", url):
                    cal_id = unquote(match.group(1))
                    event_id = unquote(match.group(2))
                    return (
                        f"Event not found: {event_id}\n"
                        f"  Calendar: {cal_id}\n"
                        f"  Tip: Use 'jean-claude gcal list' or 'jean-claude gcal search' to find valid event IDs"
                    )
                # Calendar events list: /calendars/CAL_ID/events (no specific event)
                if match := re.search(r"/calendars/([^/]+)/events", url):
                    cal_id = unquote(match.group(1))
                    return (
                        f"Calendar not found: {cal_id}\n"
                        f"  Tip: Use 'jean-claude gcal calendars' to list available calendars"
                    )
        return super()._http_error_message(e)


def calendar_display_name(cal: dict) -> str:
    """Display name for a calendarList entry.

    Google stores a user's rename of a calendar they do not own in
    ``summaryOverride``, leaving ``summary`` as the owner's name (often a raw
    email or feed URL). The override is what the user sees in Google Calendar,
    so it is the name they will type at this CLI.
    """
    return cal.get("summaryOverride") or cal.get("summary") or cal["id"]


def get_calendar():
    return build_service("calendar", "v3")


def list_calendars(
    service, with_stats: bool = False, user_email: str | None = None
) -> list[dict]:
    """Get list of calendars with access info and optional event stats.

    When with_stats=True, also fetches:
    - upcoming: total events in next 30 days
    - organized: events where user is organizer (actively created)
    - invited: events where user is an attendee (invited by someone else)

    The organized/invited split helps distinguish active calendars from "block"
    calendars that just show someone else's events.
    """
    result = service.calendarList().list().execute()
    calendars = []

    # Time range for stats: next 30 days
    now = datetime.now(LOCAL_TZ)
    time_min = now.isoformat()
    time_max = (now + timedelta(days=30)).isoformat()

    for item in result.get("items", []):
        calendar_data = {
            "id": item["id"],
            "name": calendar_display_name(item),
            "primary": item.get("primary", False),
            "accessRole": item.get("accessRole"),
        }

        if with_stats:
            # Fetch upcoming events for this calendar
            try:
                events, _ = fetch_events(
                    service,
                    [(item["id"], calendar_data["name"])],
                    {"timeMin": time_min, "timeMax": time_max},
                )
                calendar_data["upcoming"] = len(events)

                # Count organized vs invited events (requires user email)
                if user_email:
                    user_email_lower = user_email.lower()
                    organized = 0
                    invited = 0
                    for event in events:
                        organizer_email = event.get("organizer", {}).get("email", "")

                        if organizer_email.lower() == user_email_lower:
                            organized += 1
                        elif any(
                            a.get("email", "").lower() == user_email_lower
                            for a in event.get("attendees", [])
                        ):
                            invited += 1

                    calendar_data["organized"] = organized
                    calendar_data["invited"] = invited
            except Exception:
                # Some calendars might not allow event listing (e.g., freeBusyReader)
                calendar_data["upcoming"] = None

        calendars.append(calendar_data)

    # Sort: primary first, then by relevance (organized + invited), then total upcoming
    def sort_key(c):
        # Primary always first (0), others after (1)
        primary_order = 0 if c["primary"] else 1
        # Higher relevance first (events user is involved in)
        relevance = -((c.get("organized") or 0) + (c.get("invited") or 0))
        # Higher event counts first (negative for descending)
        event_order = -(c.get("upcoming") or 0)
        return (primary_order, relevance, event_order, c["name"].lower())

    calendars.sort(key=sort_key)
    return calendars


def resolve_calendar_id(calendar: str) -> str:
    """Resolve calendar argument to a calendar ID.

    Args:
        calendar: Calendar ID, email, name substring, or "primary"

    Returns:
        The calendar ID to use with the API.

    Raises:
        JeanClaudeError: If calendar not found or name is ambiguous.
    """
    return resolve_calendar_ids((calendar,) if calendar else ())[0][0]


def resolve_calendar_ids(
    calendars: tuple[str, ...],
) -> list[tuple[str, str]]:
    """Resolve multiple calendar arguments to (id, name) pairs.

    Args:
        calendars: Tuple of calendar strings (IDs, emails, or name substrings).
                   Empty tuple defaults to [("primary", "primary")].

    Returns:
        List of (calendar_id, calendar_name) tuples.

    Raises:
        JeanClaudeError: If any calendar not found or name is ambiguous.
    """
    if not calendars:
        return [("primary", "primary")]

    # Fetch calendar list once
    service = get_calendar()
    result = service.calendarList().list().execute()
    all_calendars = result.get("items", [])

    # Build lookup by ID
    cal_by_id = {c["id"]: c for c in all_calendars}

    resolved = []
    for calendar in calendars:
        if not calendar or calendar == "primary":
            # Find the primary calendar's name
            for c in all_calendars:
                if c.get("primary"):
                    resolved.append((c["id"], calendar_display_name(c)))
                    break
            else:
                resolved.append(("primary", "primary"))
            continue

        # If it's an exact match for a calendar ID, use directly
        if calendar in cal_by_id:
            cal = cal_by_id[calendar]
            resolved.append((calendar, calendar_display_name(cal)))
            continue

        # Search by name substring
        matches = []
        for cal in all_calendars:
            if calendar.lower() in calendar_display_name(cal).lower():
                matches.append(cal)

        if not matches:
            available = [
                f"  - {calendar_display_name(c)} ({c['id']})" for c in all_calendars
            ]
            raise JeanClaudeError(
                f"No calendar found matching '{calendar}'. Available calendars:\n"
                + "\n".join(available)
            )

        if len(matches) > 1:
            names = [f"  - {calendar_display_name(c)} ({c['id']})" for c in matches]
            raise JeanClaudeError(
                f"Multiple calendars match '{calendar}':\n" + "\n".join(names)
            )

        resolved.append((matches[0]["id"], calendar_display_name(matches[0])))

    return resolved


def get_event_start(event: dict) -> str:
    """Get the start time of an event as ISO string (dateTime or date)."""
    start = event.get("start", {})
    return start.get("dateTime", start.get("date", ""))


# The API's largest page, so fetching everything takes the fewest requests.
_MAX_PAGE_SIZE = 2500


def _start_instant(event: dict) -> datetime:
    """When an event starts, comparable across calendars in other time zones.

    All-day events start at local midnight.
    """
    start = event["start"]
    if "dateTime" in start:
        return datetime.fromisoformat(start["dateTime"])
    return datetime.fromisoformat(start["date"]).replace(tzinfo=LOCAL_TZ)


# Where each calendar's stream resumes: the token of the API page holding its
# next event (None for the first page), and that event's ID (None for the
# page's start). The ID, not an index, marks the spot, since the page can
# shift between requests: search's window starts at "now", and events get
# added and removed. Calendars with no events left have no entry.
Positions = dict[str, tuple[str | None, str | None]]


class _CalendarCursor:
    """Read position in one calendar's events: the fetched page and the next item."""

    def __init__(
        self,
        service,
        calendar_id: str,
        calendar_name: str,
        params: dict,
        page_size: int,
        position: tuple[str | None, str | None],
    ):
        self.service = service
        self.calendar_id = calendar_id
        self.calendar_name = calendar_name
        self.params = params
        self.page_size = page_size
        page_token, next_id = position
        self._fetch(page_token)
        # If the event is gone, restart the page: repeating events beats
        # skipping them.
        ids = [event["id"] for event in self.items]
        self.index = ids.index(next_id) if next_id in ids else 0
        self._skip_exhausted_pages()

    def _fetch(self, page_token: str | None) -> None:
        result = (
            self.service.events()
            .list(
                calendarId=self.calendar_id,
                singleEvents=True,
                orderBy="startTime",
                maxResults=self.page_size,
                pageToken=page_token,
                **self.params,
            )
            .execute()
        )
        self.page_token = page_token
        self.items = result.get("items", [])
        self.next_page_token = result.get("nextPageToken")
        self.index = 0

    def _skip_exhausted_pages(self) -> None:
        # Pages can be empty and still carry a token, so loop.
        while self.index >= len(self.items) and self.next_page_token:
            self._fetch(self.next_page_token)

    @property
    def head(self) -> dict | None:
        return self.items[self.index] if self.index < len(self.items) else None

    def pop(self) -> dict:
        event = self.items[self.index]
        self.index += 1
        self._skip_exhausted_pages()
        event["calendar_id"] = self.calendar_id
        event["calendar_name"] = self.calendar_name
        return event


def _encode_page_token(
    calendar_ids: list[tuple[str, str]], page_size: int, positions: Positions
) -> str:
    payload = {
        "calendars": [calendar_id for calendar_id, _ in calendar_ids],
        "page_size": page_size,
        "positions": positions,
    }
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()


def _decode_page_token(
    page_token: str, calendar_ids: list[tuple[str, str]]
) -> tuple[int, Positions]:
    try:
        payload = json.loads(base64.urlsafe_b64decode(page_token.encode()))
        calendars, page_size = payload["calendars"], payload["page_size"]
        positions = {
            calendar_id: (token, next_id)
            for calendar_id, (token, next_id) in payload["positions"].items()
        }
        if not 1 <= page_size <= _MAX_PAGE_SIZE or not set(positions) <= set(calendars):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise JeanClaudeError(
            "Invalid --page-token. Pass the nextPageToken from the previous "
            "response unchanged."
        ) from None
    if calendars != [calendar_id for calendar_id, _ in calendar_ids]:
        raise JeanClaudeError(
            "--page-token came from a request for different calendars. Pass the "
            "same --calendar options as the request that returned it."
        )
    return page_size, positions


def fetch_events(
    service,
    calendar_ids: list[tuple[str, str]],
    params: dict,
    max_results: int | None = None,
    page_token: str | None = None,
) -> tuple[list[dict], str | None]:
    """List events from several calendars as one stream ordered by start time.

    ``params`` are the ``events().list`` filters (time range, query), shared by
    every calendar. Recurring events are expanded into instances, since only
    then does the API order by start time. Each event gains ``calendar_id`` and
    ``calendar_name``.

    Without ``max_results``, every page of every calendar is fetched and no
    token is returned. With it, returns the first ``max_results`` events of the
    merged stream and, if any remain, a token that resumes after them. The
    stream can stop partway through one calendar's API page, so the token
    records a position within each calendar (see ``Positions``) rather than
    the API's own token.
    """
    if page_token:
        page_size, positions = _decode_page_token(page_token, calendar_ids)
    else:
        page_size = max_results or _MAX_PAGE_SIZE
        positions = {calendar_id: (None, None) for calendar_id, _ in calendar_ids}

    cursors = [
        _CalendarCursor(
            service,
            calendar_id,
            calendar_name,
            params,
            page_size,
            positions[calendar_id],
        )
        for calendar_id, calendar_name in calendar_ids
        if calendar_id in positions
    ]

    events = []
    while max_results is None or len(events) < max_results:
        heads = [(c.head, c) for c in cursors if c.head is not None]
        if not heads:
            break
        _, cursor = min(heads, key=lambda head: _start_instant(head[0]))
        events.append(cursor.pop())

    positions = {
        c.calendar_id: (c.page_token, c.head["id"])
        for c in cursors
        if c.head is not None
    }
    if not positions:
        return events, None
    return events, _encode_page_token(calendar_ids, page_size, positions)


def parse_datetime(s: str) -> datetime:
    """Parse datetime from various formats including relative dates.

    Supports:
        - ISO 8601: "2024-01-15", "2024-01-15T14:00:00", "2024-01-15T14:00:00-06:00"
        - Relative: "today", "tomorrow", "yesterday"
        - Named days: "monday", "next friday", "last tuesday"
        - Relative periods: "3 days", "1 week", "in 2 hours"

    Returns a timezone-aware datetime when the input includes a UTC offset,
    otherwise returns a naive datetime.
    """
    # Try ISO 8601 first (handles timezone offsets like -06:00)
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        pass

    # Fall back to dateparser for relative dates
    parsed = dateparser.parse(
        s,
        settings={
            "PREFER_DATES_FROM": "future",
            "RELATIVE_BASE": datetime.now(),
        },
    )
    if parsed:
        return parsed

    raise click.BadParameter(f"Cannot parse datetime: {s}")


def calculate_all_day_dates(
    start: str, end: str | None, duration: int | None
) -> tuple[str, str]:
    """Calculate start/end dates for all-day events.

    Returns (start_date, end_date) as YYYY-MM-DD strings.
    Note: end_date is exclusive per Google Calendar API.
    """
    start_dt = parse_datetime(start)
    start_date = start_dt.strftime("%Y-%m-%d")
    if end:
        end_dt = parse_datetime(end)
        end_date = (end_dt + timedelta(days=1)).strftime("%Y-%m-%d")
    elif duration:
        end_date = (start_dt + timedelta(days=duration)).strftime("%Y-%m-%d")
    else:
        end_date = (start_dt + timedelta(days=1)).strftime("%Y-%m-%d")
    return start_date, end_date


def _ensure_aware(dt: datetime) -> datetime:
    """Make a datetime timezone-aware, preserving existing tzinfo."""
    return dt if dt.tzinfo else dt.replace(tzinfo=LOCAL_TZ)


def _empty_search_hint(
    query: str, days: int, calendar_ids: list[tuple[str, str]]
) -> str:
    """Explain why a search found nothing, so empty isn't read as absent.

    Google matches whole indexed words, not substrings, and only within the
    requested window and calendars. Without this, an agent sees `{"events": []}`
    and cannot tell "nothing is scheduled" from "that query cannot match".
    """
    names = ", ".join(name for _, name in calendar_ids)
    return (
        f"No events matched '{query}'. Empty does not mean nothing is scheduled: "
        "Google matches whole words (case-insensitive), not substrings. "
        "'birthday' matches 'Alice Birthday', while 'irthday' and 'birthd' "
        f"match nothing. This search covered the next {days} days on {names}, "
        "and never past events. Retry with a full word, widen --days, add "
        "--calendar, or use 'gcal list' over the range and filter the JSON."
    )


@click.group(cls=CalendarErrorHandlingGroup)
def cli():
    """Google Calendar CLI - list, create, and search events."""
    pass


@cli.command()
def calendars():
    """List available calendars. Returns JSON array."""
    click.echo(json.dumps(list_calendars(get_calendar()), indent=2))


@cli.command()
@click.option(
    "--from",
    "from_date",
    default="today",
    help="Start date (e.g., 2024-01-15, today). Relative dates prefer future.",
)
@click.option(
    "--to",
    "to_date",
    default="1 week",
    help="End date (e.g., friday, '3 days'). Relative dates prefer future.",
)
@click.option(
    "--calendar",
    "calendars",
    multiple=True,
    required=True,
    help="Calendar ID, email, or name (repeatable, required)",
)
def freebusy(from_date: str, to_date: str, calendars: tuple[str, ...]):
    """Check availability across calendars.

    Returns busy time ranges for each calendar.

    \b
    Examples:
        jean-claude gcal freebusy --calendar "Work"
        jean-claude gcal freebusy --calendar "Work" --calendar "Personal" --to "3 days"
    """
    calendar_ids = resolve_calendar_ids(calendars)

    time_min = _ensure_aware(parse_datetime(from_date))
    time_max = _ensure_aware(parse_datetime(to_date)).replace(
        hour=23, minute=59, second=59
    )

    # If to_date parsed to before from_date, it's likely a duration like "1 week"
    # that dateparser interpreted relative to now. Fall back to 7 days from start.
    if time_max <= time_min:
        time_max = time_min + timedelta(days=7)

    service = get_calendar()
    body = {
        "timeMin": time_min.isoformat(),
        "timeMax": time_max.isoformat(),
        "items": [{"id": cal_id} for cal_id, _ in calendar_ids],
    }

    result = service.freebusy().query(body=body).execute()

    # Output as list to avoid duplicate name collisions
    output = []
    id_to_name = {cal_id: name for cal_id, name in calendar_ids}
    for cal_id, cal_data in result.get("calendars", {}).items():
        output.append(
            {
                "id": cal_id,
                "name": id_to_name.get(cal_id, cal_id),
                "busy": cal_data.get("busy", []),
                "errors": cal_data.get("errors", []),
            }
        )

    click.echo(json.dumps(output, indent=2))


@cli.command("list")
@click.option("--days", default=1, help="Number of days to show (default: 1)")
@click.option(
    "--from",
    "from_date",
    help="Start date (e.g., 2024-01-15, today, monday). Relative dates prefer future.",
)
@click.option(
    "--to",
    "to_date",
    help="End date (e.g., 2024-01-20, friday). Relative dates prefer future.",
)
@click.option("-n", "--max-results", type=int, help="Maximum events to return per page")
@click.option("--page-token", help="Token for next page of results")
@click.option(
    "--calendar",
    multiple=True,
    help="Calendar ID, email, or name (repeatable; default: primary)",
)
def list_events(
    days: int,
    from_date: str,
    to_date: str,
    max_results: int,
    page_token: str,
    calendar: tuple[str, ...],
):
    """List calendar events. Returns JSON object: {events: [...], nextPageToken?: ...}."""
    calendar_ids = resolve_calendar_ids(calendar)

    if from_date:
        time_min = _ensure_aware(parse_datetime(from_date))
    else:
        time_min = datetime.now(LOCAL_TZ).replace(
            hour=0, minute=0, second=0, microsecond=0
        )

    if to_date:
        time_max = _ensure_aware(parse_datetime(to_date)).replace(
            hour=23, minute=59, second=59
        )
    else:
        time_max = time_min + timedelta(days=days)

    events, next_page_token = fetch_events(
        get_calendar(),
        calendar_ids,
        {
            "timeMin": time_min.isoformat(),
            "timeMax": time_max.isoformat(),
        },
        max_results,
        page_token,
    )

    output = paginated_output("events", events, next_page_token)
    click.echo(json.dumps(output, indent=2))


@cli.command()
@click.argument("summary")
@click.option(
    "--start",
    required=True,
    help="Start time (e.g., 2024-01-15 14:00, tomorrow 2pm)",
)
@click.option("--end", help="End time (e.g., 2024-01-15 15:00, tomorrow 3pm)")
@click.option("--duration", type=int, help="Duration in minutes (or days if --all-day)")
@click.option(
    "--all-day", "all_day", is_flag=True, help="Create all-day event (uses date only)"
)
@click.option("--location", help="Event location")
@click.option("--description", help="Event description")
@click.option("--attendees", help="Comma-separated attendee emails")
@click.option(
    "--timezone",
    "tz",
    help="IANA timezone for the event (e.g., America/Denver). Defaults to local timezone.",
)
@click.option(
    "--notify/--no-notify",
    default=True,
    help="Send invitation emails to attendees (default: notify)",
)
@click.option(
    "--calendar",
    default="primary",
    help="Calendar ID, email, or name (default: primary)",
)
def create(
    summary: str,
    start: str,
    end: str,
    duration: int,
    all_day: bool,
    location: str,
    description: str,
    attendees: str,
    tz: str,
    notify: bool,
    calendar: str,
):
    """Create a calendar event.

    SUMMARY: Event title

    \b
    Examples:
        jean-claude gcal create "Meeting" --start "2024-01-15 14:00"
        jean-claude gcal create "Vacation" --start 2024-01-15 --end 2024-01-20 --all-day
    """
    if all_day:
        start_date, end_date = calculate_all_day_dates(start, end, duration)
        event_body = {
            "summary": summary,
            "start": {"date": start_date},
            "end": {"date": end_date},
        }
    else:
        start_dt = parse_datetime(start)
        if end:
            end_dt = parse_datetime(end)
        elif duration:
            end_dt = start_dt + timedelta(minutes=duration)
        else:
            end_dt = start_dt + timedelta(hours=1)

        event_tz = tz or TIMEZONE
        event_body = {
            "summary": summary,
            "start": {"dateTime": start_dt.isoformat(), "timeZone": event_tz},
            "end": {"dateTime": end_dt.isoformat(), "timeZone": event_tz},
        }

    if location:
        event_body["location"] = location
    if description:
        event_body["description"] = description
    if attendees:
        event_body["attendees"] = [{"email": e} for e in _parse_emails(attendees)]

    calendar_id = resolve_calendar_id(calendar)
    result = (
        get_calendar()
        .events()
        .insert(
            calendarId=calendar_id,
            body=event_body,
            sendUpdates="all" if notify else "none",
        )
        .execute()
    )
    logger.info("Event created", event_id=result["id"])
    click.echo(json.dumps(result, indent=2))


@cli.command()
@click.argument("query")
@click.option("--days", default=30, help="Days to search (default: 30)")
@click.option("-n", "--max-results", type=int, help="Maximum events to return per page")
@click.option("--page-token", help="Token for next page of results")
@click.option(
    "--calendar",
    multiple=True,
    help="Calendar ID, email, or name (repeatable; default: primary)",
)
def search(
    query: str, days: int, max_results: int, page_token: str, calendar: tuple[str, ...]
):
    """Search calendar events. Returns JSON object: {events: [...], nextPageToken?: ...}.

    QUERY: Whole words to match against an event's summary, description,
    location, and attendee names/emails.

    Google indexes terms rather than substrings, so matching is whole-word and
    case-insensitive: "birthday" matches "Alice Birthday", while "irthday",
    "birthd", and "birthdays" match nothing. Every word in a multi-word
    query must match.

    The search covers only the window from now to --days ahead, on --calendar
    (default: primary). Past events never match. To filter on a substring, use
    'gcal list' over the range and filter the JSON yourself.
    """
    calendar_ids = resolve_calendar_ids(calendar)
    time_min = datetime.now(LOCAL_TZ)
    time_max = time_min + timedelta(days=days)

    events, next_page_token = fetch_events(
        get_calendar(),
        calendar_ids,
        {
            "timeMin": time_min.isoformat(),
            "timeMax": time_max.isoformat(),
            "q": query,
        },
        max_results,
        page_token,
    )

    output = paginated_output("events", events, next_page_token)
    if not events:
        output["hint"] = _empty_search_hint(query, days, calendar_ids)
    click.echo(json.dumps(output, indent=2))


@cli.command()
@click.option(
    "--days", type=int, help="Limit to events within N days (default: no limit)"
)
@click.option(
    "--expand",
    is_flag=True,
    help="Show all instances instead of collapsing recurring events",
)
@click.option(
    "--calendar",
    multiple=True,
    help="Calendar ID, email, or name (repeatable; default: primary)",
)
def invitations(days: int | None, expand: bool, calendar: tuple[str, ...]):
    """List pending calendar invitations. Returns JSON array.

    Shows all future events where you are an attendee and haven't responded yet.
    Recurring events are collapsed into a single entry with instanceCount.
    Use the parent ID to respond to all instances at once.
    Use --expand to see all individual instances.
    """
    calendar_ids = resolve_calendar_ids(calendar)
    time_min = datetime.now(LOCAL_TZ)

    params = {
        "timeMin": time_min.isoformat(),
    }
    if days is not None:
        params["timeMax"] = (time_min + timedelta(days=days)).isoformat()
    events, _ = fetch_events(get_calendar(), calendar_ids, params)

    # Filter to events where user is attendee with needsAction status
    pending = [
        event
        for event in events
        if any(
            attendee.get("self") and attendee.get("responseStatus") == "needsAction"
            for attendee in event.get("attendees", [])
        )
    ]

    # If --expand, return all instances without collapsing
    if expand:
        click.echo(json.dumps(pending, indent=2))
        return

    # Collapse recurring events into single entries
    recurring_groups: dict[str, list[dict]] = {}
    standalone = []

    for event in pending:
        parent_id = event.get("recurringEventId")
        if parent_id:
            if parent_id not in recurring_groups:
                recurring_groups[parent_id] = []
            recurring_groups[parent_id].append(event)
        else:
            standalone.append(event)

    # Build output: standalone events + collapsed recurring series
    output = []

    # Add standalone events (sorted by start time, which they already are)
    for event in standalone:
        modified = event.copy()
        modified["recurring"] = False
        output.append(modified)

    # Add collapsed recurring series
    for parent_id, instances in recurring_groups.items():
        # Use first instance as template, but replace ID with parent ID
        first = instances[0].copy()
        first["id"] = parent_id
        first["recurring"] = True
        first["instanceCount"] = len(instances)
        # Remove instance-specific fields
        first.pop("recurringEventId", None)
        first.pop("originalStartTime", None)
        output.append(first)

    # Sort by start time
    output.sort(key=get_event_start)

    click.echo(json.dumps(output, indent=2))


@cli.command()
@click.argument("event_id")
@click.option(
    "--accept", "response", flag_value="accepted", help="Accept the invitation"
)
@click.option(
    "--decline", "response", flag_value="declined", help="Decline the invitation"
)
@click.option(
    "--tentative", "response", flag_value="tentative", help="Tentatively accept"
)
@click.option(
    "--notify/--no-notify", default=True, help="Notify organizer (default: notify)"
)
@click.option(
    "--calendar",
    default="primary",
    help="Calendar ID, email, or name (default: primary)",
)
def respond(event_id: str, response: str, notify: bool, calendar: str):
    """Respond to a calendar invitation.

    EVENT_ID: The event ID (from invitations or list output)

    \b
    Examples:
        jean-claude gcal respond EVENT_ID --accept
        jean-claude gcal respond EVENT_ID --decline --no-notify
        jean-claude gcal respond EVENT_ID --tentative
    """
    if not response:
        raise click.UsageError("Must specify --accept, --decline, or --tentative")

    calendar_id = resolve_calendar_id(calendar)
    service = get_calendar()

    # Get the event from the specified calendar
    event = service.events().get(calendarId=calendar_id, eventId=event_id).execute()

    # Find the user's attendee entry and update their response
    attendees = event.get("attendees", [])
    if not attendees:
        raise JeanClaudeError(
            "This event has no attendees. You can only respond to invitations."
        )

    user_found = False
    for attendee in attendees:
        if attendee.get("self"):
            attendee["responseStatus"] = response
            user_found = True
            break

    if not user_found:
        raise JeanClaudeError("You are not an attendee of this event.")

    # Update the event with new response status
    send_updates = "all" if notify else "none"
    service.events().patch(
        calendarId=calendar_id,
        eventId=event_id,
        body={"attendees": attendees},
        sendUpdates=send_updates,
    ).execute()

    logger.info(
        "Invitation response sent",
        event_id=event_id,
        response=response,
        notified=notify,
    )
    click.echo(
        json.dumps(
            {"eventId": event_id, "response": response, "notified": notify}, indent=2
        )
    )


@cli.command()
@click.argument("event_id")
@click.option(
    "--notify/--no-notify",
    default=True,
    help="Send cancellation emails to attendees (default: notify)",
)
@click.option(
    "--calendar",
    default="primary",
    help="Calendar ID, email, or name (default: primary)",
)
def delete(event_id: str, notify: bool, calendar: str):
    """Delete/cancel a calendar event.

    EVENT_ID: The event ID (from list or search output)
    """
    calendar_id = resolve_calendar_id(calendar)
    send_updates = "all" if notify else "none"
    get_calendar().events().delete(
        calendarId=calendar_id, eventId=event_id, sendUpdates=send_updates
    ).execute()
    logger.info("Event deleted", event_id=event_id, notified=notify)
    click.echo(
        json.dumps({"eventId": event_id, "deleted": True, "notified": notify}, indent=2)
    )


@cli.command()
@click.argument("event_id")
@click.option("--summary", help="New event title")
@click.option("--start", help="New start time (e.g., 2024-01-15 14:00, tomorrow 2pm)")
@click.option("--end", help="New end time (e.g., 2024-01-15 15:00, tomorrow 3pm)")
@click.option(
    "--duration", type=int, help="New duration in minutes (or days if --all-day)"
)
@click.option(
    "--all-day",
    "all_day",
    is_flag=True,
    help="Make this an all-day event (uses date only)",
)
@click.option("--location", help="New location")
@click.option("--description", help="New description")
@click.option(
    "--attendees",
    help="Comma-separated attendee emails (replaces the list; people kept keep their responses)",
)
@click.option("--add-attendees", help="Comma-separated emails to invite")
@click.option("--remove-attendees", help="Comma-separated emails to uninvite")
@click.option(
    "--timezone",
    "tz",
    help="IANA timezone for the event (e.g., America/Denver). Defaults to local timezone.",
)
@click.option(
    "--notify/--no-notify",
    default=True,
    help="Send update emails to attendees (default: notify)",
)
@click.option(
    "--calendar",
    default="primary",
    help="Calendar ID, email, or name (default: primary)",
)
def update(
    event_id: str,
    summary: str,
    start: str,
    end: str,
    duration: int,
    all_day: bool,
    location: str,
    description: str,
    attendees: str,
    add_attendees: str,
    remove_attendees: str,
    tz: str,
    notify: bool,
    calendar: str,
):
    """Update/modify an existing calendar event.

    EVENT_ID: The event ID (from list or search output)

    Only specified fields are updated; others remain unchanged. Attendees who
    stay on the event keep their response, optional flag, and organizer entry.

    \b
    Examples:
        jean-claude gcal update EVENT_ID --start "tomorrow 2pm"
        jean-claude gcal update EVENT_ID --add-attendees bob@example.com
        jean-claude gcal update EVENT_ID --remove-attendees alice@example.com
    """
    if attendees and (add_attendees or remove_attendees):
        raise click.UsageError(
            "--attendees replaces the whole list; use it alone, or use "
            "--add-attendees/--remove-attendees to change part of it"
        )

    calendar_id = resolve_calendar_id(calendar)
    service = get_calendar()

    # Get existing event
    event = service.events().get(calendarId=calendar_id, eventId=event_id).execute()

    # Update only provided fields
    if summary:
        event["summary"] = summary
    if location:
        event["location"] = location
    if description:
        event["description"] = description
    if attendees or add_attendees or remove_attendees:
        event["attendees"] = _edit_attendees(
            event.get("attendees", []), attendees, add_attendees, remove_attendees
        )

    if all_day:
        if not start:
            raise click.UsageError("--all-day requires --start to specify the date")
        start_date, end_date = calculate_all_day_dates(start, end, duration)
        event["start"] = {"date": start_date}
        event["end"] = {"date": end_date}
    elif start:
        start_dt = parse_datetime(start)
        event_tz = tz or TIMEZONE
        old_start = event.get("start", {}).get("dateTime", "")
        old_end = event.get("end", {}).get("dateTime", "")
        event["start"] = {"dateTime": start_dt.isoformat(), "timeZone": event_tz}

        if end:
            end_dt = parse_datetime(end)
        elif duration:
            end_dt = start_dt + timedelta(minutes=duration)
        else:
            # Keep same duration as before
            if old_start and old_end:
                old_duration = datetime.fromisoformat(
                    old_end.replace("Z", "+00:00")
                ) - datetime.fromisoformat(old_start.replace("Z", "+00:00"))
                end_dt = start_dt + old_duration
            else:
                end_dt = start_dt + timedelta(hours=1)

        event["end"] = {"dateTime": end_dt.isoformat(), "timeZone": event_tz}
    elif end:
        end_dt = parse_datetime(end)
        event["end"] = {"dateTime": end_dt.isoformat(), "timeZone": tz or TIMEZONE}

    send_updates = "all" if notify else "none"
    result = (
        service.events()
        .update(
            calendarId=calendar_id,
            eventId=event_id,
            body=event,
            sendUpdates=send_updates,
        )
        .execute()
    )

    logger.info("Event updated", event_id=result["id"], notified=notify)
    click.echo(json.dumps(result, indent=2))


def _parse_emails(value: str) -> list[str]:
    return [e.strip() for e in value.split(",") if e.strip()]


def _edit_attendees(
    current: list[dict],
    replace: str | None,
    add: str | None,
    remove: str | None,
) -> list[dict]:
    """Apply attendee edits, keeping existing entries for people who stay.

    An attendee entry carries more than the email (responseStatus, optional,
    organizer, self), so rebuilding entries from bare emails would make
    everyone required and reset their responses.
    """
    by_email = {a["email"].lower(): a for a in current}

    if replace:
        return [by_email.get(e.lower(), {"email": e}) for e in _parse_emails(replace)]

    result = list(current)
    if remove:
        to_remove = {e.lower() for e in _parse_emails(remove)}
        if missing := sorted(to_remove - by_email.keys()):
            raise JeanClaudeError(
                f"Not attendees of this event: {', '.join(missing)}. "
                f"Current attendees: {', '.join(a['email'] for a in current) or 'none'}"
            )
        result = [a for a in result if a["email"].lower() not in to_remove]
    if add:
        present = {a["email"].lower() for a in result}
        for email in _parse_emails(add):
            if email.lower() not in present:
                result.append({"email": email})
                present.add(email.lower())
    return result


def _parse_event_times(event: dict) -> tuple[datetime | None, datetime | None]:
    """Extract start/end datetimes from an event.

    Returns (start, end) as datetime objects, or (None, None) for all-day events.
    """
    start_data = event.get("start", {})
    end_data = event.get("end", {})

    # Skip all-day events (they have 'date' not 'dateTime')
    if "date" in start_data or "date" in end_data:
        return None, None

    start_str = start_data.get("dateTime")
    end_str = end_data.get("dateTime")

    if not start_str or not end_str:
        return None, None

    start = datetime.fromisoformat(start_str.replace("Z", "+00:00"))
    end = datetime.fromisoformat(end_str.replace("Z", "+00:00"))
    return start, end


def _events_overlap(event1: dict, event2: dict) -> bool:
    """Check if two events have overlapping times."""
    start1, end1 = _parse_event_times(event1)
    start2, end2 = _parse_event_times(event2)

    # Skip if either is all-day or has no time data
    if start1 is None or end1 is None or start2 is None or end2 is None:
        return False

    # Events overlap if one starts before the other ends
    return start1 < end2 and start2 < end1


@cli.command()
@click.option(
    "--from",
    "from_date",
    default="today",
    help="Start date (e.g., 2024-01-15, today). Relative dates prefer future.",
)
@click.option(
    "--to",
    "to_date",
    default="1 week",
    help="End date (e.g., friday, '2 weeks'). Relative dates prefer future.",
)
@click.option(
    "--calendar",
    multiple=True,
    help="Calendar ID, email, or name (repeatable; default: primary)",
)
def conflicts(from_date: str, to_date: str, calendar: tuple[str, ...]):
    """Find overlapping events (scheduling conflicts).

    Compares all timed events in the date range and reports pairs that overlap.
    All-day events are excluded from conflict detection.

    \b
    Examples:
        jean-claude gcal conflicts
        jean-claude gcal conflicts --from today --to "2 weeks"
        jean-claude gcal conflicts --calendar work --calendar personal
    """
    calendar_ids = resolve_calendar_ids(calendar)

    time_min = _ensure_aware(parse_datetime(from_date))
    time_max = _ensure_aware(parse_datetime(to_date)).replace(
        hour=23, minute=59, second=59
    )

    # If to_date is relative, ensure it's after from_date
    if time_max <= time_min:
        time_max = time_min + timedelta(days=7)

    all_events, _ = fetch_events(
        get_calendar(),
        calendar_ids,
        {
            "timeMin": time_min.isoformat(),
            "timeMax": time_max.isoformat(),
        },
    )

    # Find conflicts
    conflicts_found = []
    for i, event in enumerate(all_events):
        for other in all_events[i + 1 :]:
            if _events_overlap(event, other):
                conflicts_found.append(
                    {
                        "event1": {
                            "id": event["id"],
                            "summary": event.get("summary", "(no title)"),
                            "start": event.get("start"),
                            "end": event.get("end"),
                            "calendar": event.get("calendar_name"),
                        },
                        "event2": {
                            "id": other["id"],
                            "summary": other.get("summary", "(no title)"),
                            "start": other.get("start"),
                            "end": other.get("end"),
                            "calendar": other.get("calendar_name"),
                        },
                    }
                )

    click.echo(json.dumps({"conflicts": conflicts_found}, indent=2))
