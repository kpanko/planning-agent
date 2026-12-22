"""Pre-load context before agent runs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from planning_context.conversations import Conversation, get_recent
from planning_context.values import read_values
from todoist_api_python.api import TodoistAPI
from todoist_api_python.models import Task

from .auth import save_credentials as _save_credentials
from .config import (
    GOOGLE_CALENDAR_CREDENTIALS,
    GOOGLE_CALENDAR_ID,
    NUDGE_API_TOKEN,
    NUDGE_URL,
    TODOIST_API_KEY,
    USER_TZ,
)
from .nudge_client import INBOX_PROJECT_LINE, NudgeClient, NudgeItem

CALENDAR_NEEDS_RECONNECT = (
    "(Google Calendar needs reconnect)"
)
CALENDAR_NOT_CONNECTED = "(Google Calendar not connected)"

# Placeholders rendered into PlanningContext fields in lazy mode
# so the system prompt template (#74) and any incidental renderer
# can show them verbatim. Kept as constants so #74's prompt
# template can import the same strings — renaming a fetch tool
# only updates one place.
LAZY_TODOIST_PLACEHOLDER = (
    "(not loaded — call find_tasks / find_tasks_by_date)"
)
LAZY_CALENDAR_PLACEHOLDER = (
    "(not loaded — call get_calendar)"
)


@dataclass
class PlanningContext:
    """Pre-loaded context injected into every conversation."""

    is_lazy: bool
    values_doc: str
    recent_conversations: list[Conversation]
    todoist_snapshot: str
    calendar_snapshot: str
    current_datetime: str
    day_type: str
    inbox_project: str
    n_overdue: int
    n_upcoming: int
    n_conversations: int
    fuzzy_due_soon: str
    # Sunday-review extras: populated by build_sunday_context;
    # default empty so non-Sunday callers keep working.
    rules_doc: str = ""
    observations_doc: str = ""
    deferral_summary: str = ""


def _compute_day_type() -> str:
    """Determine day type from current weekday."""
    weekday = datetime.now(ZoneInfo(USER_TZ)).weekday()
    if weekday in (5, 6):
        return "weekend"
    if weekday in (0, 4):  # Mon, Fri
        return "remote"
    return "office"  # Tue, Wed, Thu


def _overdue_suffix(due: Any, today: date) -> str:
    """How long a task has been overdue, for the end of its line."""
    try:
        day = date.fromisoformat(str(due)[:10])
    except ValueError:
        return ""
    days = (today - day).days
    if days < 1:
        return ""
    return f" | overdue {days} day{'s' if days != 1 else ''}"


def _fmt_task(task: Task) -> str:
    """Format a Todoist task for display."""
    due: str = (
        str(task.due.date)  # pyright: ignore[reportUnknownMemberType,reportUnknownArgumentType]
        if task.due else "no due date"
    )
    recurring = (
        f" ({task.due.string})"
        if task.due and task.due.is_recurring
        else ""
    )
    priority_map = {1: "p4", 2: "p3", 3: "p2", 4: "p1"}
    priority = priority_map.get(task.priority, "p4")
    labels = (
        f" [{', '.join(task.labels)}]"
        if task.labels
        else ""
    )
    return (
        f"[{task.id}] {task.content}"
        f" | due: {due}{recurring}"
        f" | {priority}{labels}"
    )


def _fetch_todoist_snapshot(
    api: TodoistAPI,
    days_ahead: int = 14,
) -> tuple[str, int, int]:
    """Fetch overdue + next ``days_ahead`` days of tasks.

    Returns ``(snapshot, n_overdue, n_upcoming)``. Lazy mode uses
    only the counts; full mode renders the snapshot string.
    ``days_ahead=0`` returns overdue + today only, used by the
    on-demand re-plan-today mode.
    """
    lines: list[str] = []
    n_overdue = 0
    n_upcoming = 0

    try:
        overdue = [
            task
            for page in api.filter_tasks(query="overdue")
            for task in page
        ]
        n_overdue = len(overdue)
        today = datetime.now(ZoneInfo(USER_TZ)).date()
        if overdue:
            lines.append(f"Overdue ({len(overdue)}):")
            for t in overdue:
                due = str(
                    t.due.date  # pyright: ignore[reportUnknownMemberType,reportUnknownArgumentType]
                    if t.due else ""
                )
                lines.append(
                    f"  {_fmt_task(t)}{_overdue_suffix(due, today)}"
                )

        end = today + timedelta(days=days_ahead)
        after = (
            (today - timedelta(days=1))
            .strftime("%Y-%m-%d")
        )
        before = (
            (end + timedelta(days=1))
            .strftime("%Y-%m-%d")
        )
        query = (
            f"due after: {after} & due before: {before}"
        )
        upcoming = [
            task
            for page in api.filter_tasks(query=query)
            for task in page
        ]
        n_upcoming = len(upcoming)
        if upcoming:
            if days_ahead == 0:
                header = f"\nToday ({len(upcoming)}):"
            else:
                header = (
                    f"\nNext {days_ahead} days"
                    f" ({len(upcoming)}):"
                )
            lines.append(header)
            for t in upcoming:
                lines.append(f"  {_fmt_task(t)}")

        lines.append(
            f"\nTotal: {n_overdue} overdue,"
            f" {n_upcoming} upcoming"
        )
    except Exception as exc:
        lines.append(f"Error loading Todoist tasks: {exc}")

    return "\n".join(lines), n_overdue, n_upcoming


def _snapshot_lines(
    overdue: list[str],
    upcoming: list[str],
    days_ahead: int,
) -> str:
    """Render overdue and upcoming task lines as the snapshot."""
    lines: list[str] = []
    if overdue:
        lines.append(f"Overdue ({len(overdue)}):")
        lines.extend(f"  {line}" for line in overdue)
    if upcoming:
        if days_ahead == 0:
            header = f"\nToday ({len(upcoming)}):"
        else:
            header = (
                f"\nNext {days_ahead} days"
                f" ({len(upcoming)}):"
            )
        lines.append(header)
        lines.extend(f"  {line}" for line in upcoming)
    lines.append(
        f"\nTotal: {len(overdue)} overdue,"
        f" {len(upcoming)} upcoming"
    )
    return "\n".join(lines)


def _nudge_sort_key(item: NudgeItem) -> tuple[str, str, str]:
    return (
        item.due_date.isoformat() if item.due_date else "",
        item.due_time or "",
        item.title.lower(),
    )


def _fetch_nudge_snapshot(
    client: NudgeClient,
    days_ahead: int = 14,
) -> tuple[str, int, int]:
    """Nudge's counterpart of ``_fetch_todoist_snapshot``.

    Overdue is due before today; upcoming is due from today to
    ``days_ahead`` days ahead, both included. Lines use the
    format of Nudge's MCP tools, which is the Todoist one.
    """
    try:
        items = client.open_items()
    except Exception as exc:
        return f"Error loading tasks from Nudge: {exc}", 0, 0

    today = datetime.now(ZoneInfo(USER_TZ)).date()
    end = today + timedelta(days=days_ahead)
    dated = sorted(
        (i for i in items if i.due_date is not None),
        key=_nudge_sort_key,
    )
    overdue = [
        i.line() + _overdue_suffix(i.due_date, today)
        for i in dated
        if i.due_date is not None and i.due_date < today
    ]
    upcoming = [
        i.line() for i in dated
        if i.due_date is not None and today <= i.due_date <= end
    ]
    return (
        _snapshot_lines(overdue, upcoming, days_ahead),
        len(overdue),
        len(upcoming),
    )


def fetch_nudge_snapshot(days_ahead: int = 14) -> tuple[str, int, int]:
    """Open a client from config and fetch the snapshot."""
    with NudgeClient(NUDGE_URL, NUDGE_API_TOKEN) as client:
        return _fetch_nudge_snapshot(client, days_ahead)


def fetch_calendar_snapshot(days: int = 14) -> str:
    """Fetch next ``days`` days of Google Calendar events.

    Returns a formatted string of events, or a short
    fallback message if credentials are absent or the
    API call fails.
    """
    if not GOOGLE_CALENDAR_CREDENTIALS.exists():
        return CALENDAR_NOT_CONNECTED

    if not GOOGLE_CALENDAR_ID:
        return "(GOOGLE_CALENDAR_ID not set)"

    from google.auth.exceptions import RefreshError  # pyright: ignore[reportUnknownVariableType]

    try:
        from google.oauth2.credentials import Credentials  # pyright: ignore[reportUnknownVariableType]
        from googleapiclient.discovery import build as gcal_build  # pyright: ignore[reportUnknownVariableType]

        try:
            creds: Any = Credentials.from_authorized_user_file(  # pyright: ignore[reportUnknownMemberType]
                str(GOOGLE_CALENDAR_CREDENTIALS),
                scopes=["https://www.googleapis.com/auth/calendar.readonly"],
            )
        except ValueError:
            # A damaged file: only connecting again replaces it.
            return CALENDAR_NEEDS_RECONNECT
        service: Any = gcal_build(  # pyright: ignore[reportUnknownVariableType]
            "calendar", "v3", credentials=creds
        )

        today = datetime.now(ZoneInfo(USER_TZ)).date()
        end_date = today + timedelta(days=days - 1)
        time_min = (
            datetime.combine(today, datetime.min.time())
            .isoformat() + "Z"
        )
        time_max = (
            datetime.combine(
                end_date,
                datetime.max.time().replace(microsecond=0),
            )
            .isoformat() + "Z"
        )

        events_result: dict[str, Any] = cast(
            dict[str, Any],
            service.events()  # pyright: ignore[reportUnknownMemberType]
            .list(
                calendarId=GOOGLE_CALENDAR_ID,
                timeMin=time_min,
                timeMax=time_max,
                singleEvents=True,
                orderBy="startTime",
            )
            .execute(),
        )
        # Persist refreshed tokens so the next call
        # gets a valid access token from disk.
        _save_credentials(creds)  # pyright: ignore[reportUnknownArgumentType]

        events: list[dict[str, Any]] = cast(
            list[dict[str, Any]],
            events_result.get("items", []),
        )

        if not events:
            return f"No calendar events in next {days} days."

        lines: list[str] = []
        for ev in events:
            start_obj: dict[str, str] = ev.get(
                "start", {}
            )
            start: str = start_obj.get(
                "dateTime",
                start_obj.get("date", "?"),
            )
            summary: str = str(
                ev.get("summary", "(no title)")
            )
            # Trim to just date+time for readability
            if "T" in start:
                dt = datetime.fromisoformat(
                    start.replace("Z", "+00:00")
                )
                start = dt.strftime("%a %b %d %I:%M %p")
            lines.append(f"  {start}: {summary}")

        return f"Next {days} days:\n" + "\n".join(lines)

    except RefreshError:
        return CALENDAR_NEEDS_RECONNECT
    except Exception as exc:
        return f"(Google Calendar error: {exc})"


def _fetch_inbox_project(api: TodoistAPI) -> str:
    """Look up the Inbox project ID at startup."""
    try:
        for page in api.get_projects():
            for p in page:
                if p.is_inbox_project:
                    return f"Inbox project: {p.name} (ID: {p.id})"
    except Exception as exc:
        return f"(Could not look up Inbox: {exc})"
    return "(Inbox project not found)"


def _format_fuzzy_due_soon() -> str:
    """Return formatted fuzzy-recurring due-soon tasks."""
    from planning_context.fuzzy_recurring import get_due_soon

    try:
        tasks = get_due_soon(14)
    except Exception as exc:
        return f"(error loading fuzzy tasks: {exc})"
    if not tasks:
        return "(none due in the next 14 days)"
    lines: list[str] = []
    for t in tasks:
        last = t.get("last_done") or "never done"
        lines.append(
            f"- {t['id']}: {t['name']}"
            f" (every {t['interval_days']} days,"
            f" last done {last})"
        )
    return "\n".join(lines)


def build_context(lazy: bool = False) -> PlanningContext:
    """Assemble planning context for a conversation.

    ``lazy=True`` skips the GCal fetch and the rendered task
    snapshot but still reads task counts from Todoist so the
    shape summary in the prompt has numbers. Recent
    conversations are local file reads and are always loaded;
    the prompt template decides whether to render them.
    """
    values_doc = read_values()
    conversations = get_recent(count=3)

    n_overdue = 0
    n_upcoming = 0

    if NUDGE_API_TOKEN:
        snapshot, n_overdue, n_upcoming = fetch_nudge_snapshot()
        todoist_snapshot = (
            LAZY_TODOIST_PLACEHOLDER if lazy else snapshot
        )
        inbox_project = INBOX_PROJECT_LINE
    elif TODOIST_API_KEY:
        api = TodoistAPI(TODOIST_API_KEY)
        # Lazy mode still fetches from Todoist: the API is free
        # and we want exact counts in the shape summary (#74).
        # The cost we save is prompt tokens, not API calls.
        snapshot, n_overdue, n_upcoming = (
            _fetch_todoist_snapshot(api)
        )
        if lazy:
            todoist_snapshot = LAZY_TODOIST_PLACEHOLDER
        else:
            todoist_snapshot = snapshot
        inbox_project = _fetch_inbox_project(api)
    else:
        todoist_snapshot = "(Todoist not connected)"
        inbox_project = "(Todoist not connected)"

    if lazy:
        calendar_snapshot = LAZY_CALENDAR_PLACEHOLDER
    else:
        calendar_snapshot = fetch_calendar_snapshot()

    now = datetime.now(ZoneInfo(USER_TZ))
    current_datetime = now.strftime("%A, %B %d, %Y %I:%M %p")
    day_type = _compute_day_type()

    fuzzy_due_soon = _format_fuzzy_due_soon()

    return PlanningContext(
        is_lazy=lazy,
        values_doc=values_doc,
        recent_conversations=conversations,
        todoist_snapshot=todoist_snapshot,
        calendar_snapshot=calendar_snapshot,
        current_datetime=current_datetime,
        day_type=day_type,
        inbox_project=inbox_project,
        n_overdue=n_overdue,
        n_upcoming=n_upcoming,
        n_conversations=len(conversations),
        fuzzy_due_soon=fuzzy_due_soon,
    )
