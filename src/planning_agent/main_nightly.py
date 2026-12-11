"""Nightly replan: reschedule overdue tasks forward."""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
import sys
from datetime import date, datetime
from zoneinfo import ZoneInfo

from todoist_api_python.api import TodoistAPI
from todoist_api_python.models import Task

from planning_agent import config
from planning_context import deferrals, rules
from todoist_scheduler.config import IGNORE_TASK_TAG
from todoist_scheduler.overdue import fetch_overdue_tasks
from todoist_scheduler.reschedule import reschedule_task

from planning_agent.horizons import PlaceableTask, place_in_horizon
from planning_agent.nudge_client import NudgeClient, NudgeItem


# Matches "<num> hr[s]/week" or "<num> hour[s] per week".
# Allows a leading "~" and decimals. Case-insensitive.
_CAPACITY_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:hr|hour)s?\s*(?:/|per)\s*week\b",
    re.IGNORECASE,
)


def _parse_capacity_from_rules(
    text: str,
    fallback: float,
) -> float:
    """Extract a weekly capacity in hours from rules.md.

    Returns the first ``N hrs/week`` (or ``N hours per week``)
    number found, or *fallback* if none matches. The rule file
    is authoritative — if the user lists multiple, the first
    wins.
    """
    match = _CAPACITY_RE.search(text or "")
    if not match:
        return fallback
    return float(match.group(1))


# A Todoist "day" duration is treated as one working day's
# worth of capacity, not 24 literal hours. Tunable if the
# default proves wrong in practice.
_HOURS_PER_TODOIST_DAY = 8.0


def _task_to_placeable(
    task: Task,
    default_hours: float,
) -> PlaceableTask:
    """Convert a Todoist Task into a PlaceableTask.

    - ``duration_hours``: Todoist's ``Duration`` (minute or
      day) if set, else *default_hours*.
    - ``deadline``: ``task.deadline.date`` parsed as a date,
      else None. (``task.due`` is the soft schedule; only
      ``task.deadline`` is the hard limit horizons must respect.)
    """
    if task.duration is None:
        hours = default_hours
    elif task.duration.unit == "minute":
        hours = task.duration.amount / 60.0
    elif task.duration.unit == "day":
        hours = task.duration.amount * _HOURS_PER_TODOIST_DAY
    else:  # Future-proof: fall back if a new DurationUnit is added upstream.
        hours = default_hours

    deadline: date | None = None
    if task.deadline is not None:
        raw = task.deadline.date  # pyright: ignore[reportUnknownMemberType,reportUnknownVariableType]
        if isinstance(raw, datetime):  # pyright: ignore[reportUnnecessaryIsInstance]
            deadline = raw.date()
        elif isinstance(raw, date):  # pyright: ignore[reportUnnecessaryIsInstance]
            deadline = raw  # pyright: ignore[reportUnknownVariableType]
        else:
            deadline = date.fromisoformat(str(raw))  # pyright: ignore[reportUnknownArgumentType]

    return PlaceableTask(
        id=task.id,
        duration_hours=hours,
        deadline=deadline,  # pyright: ignore[reportUnknownArgumentType]
    )


def plan_nightly(
    overdue: list[Task],
    today: date,
    capacity_hours: float,
    default_task_hours: float,
) -> list[tuple[Task, date]]:
    """Place each overdue task into the tiered horizon.

    Returns ``(task, target_day)`` pairs in input order. The
    horizon expands as needed — no task is dropped.
    """
    if not overdue:
        return []

    placeables = [
        _task_to_placeable(t, default_hours=default_task_hours)
        for t in overdue
    ]
    for p in placeables:
        if p.deadline is not None and p.deadline < today:
            logging.warning(
                "Deadline missed for %s (was %s); placing it today.",
                p.id,
                p.deadline.isoformat(),
            )
    placements = place_in_horizon(
        placeables,
        capacity_hours_per_week=capacity_hours,
        today=today,
    )
    return [(t, placements[t.id]) for t in overdue]


def select_nudge_overdue(
    items: list[NudgeItem],
    today: date,
    ignore_tag: str,
) -> list[NudgeItem]:
    """Nudge's counterpart of ``fetch_overdue_tasks``.

    Open items due before today, leaving out high priority (p1)
    items, items marked not to be rescheduled automatically, and
    items carrying a context named *ignore_tag* (Todoist's label
    for the same, in case an import kept it as a context).
    """
    tag = ignore_tag.lower()
    return [
        i for i in items
        if i.due_date is not None
        and i.due_date < today
        and i.priority != "high"
        and not i.do_not_auto_reschedule
        and tag not in (c.lower() for c in i.context_names)
    ]


def plan_nightly_nudge(
    overdue: list[NudgeItem],
    today: date,
    capacity_hours: float,
    default_task_hours: float,
) -> list[tuple[NudgeItem, date]]:
    """Place each overdue Nudge item into the tiered horizon.

    An item takes its Nudge duration, or *default_task_hours* if
    it has none; its Nudge deadline is the hard limit, as Todoist's
    is in ``plan_nightly``.
    """
    if not overdue:
        return []
    for i in overdue:
        if i.deadline is not None and i.deadline < today:
            logging.warning(
                "Deadline missed for %s (was %s); placing it today.",
                i.id,
                i.deadline.isoformat(),
            )
    placements = place_in_horizon(
        [
            PlaceableTask(
                id=i.id,
                duration_hours=(
                    i.duration_minutes / 60.0
                    if i.duration_minutes is not None
                    else default_task_hours
                ),
                deadline=i.deadline,
            )
            for i in overdue
        ],
        capacity_hours_per_week=capacity_hours,
        today=today,
    )
    return [(i, placements[i.id]) for i in overdue]


def _run_nightly_nudge(
    dry_run: bool,
) -> list[tuple[str, str, date]]:
    """The nightly replan against Nudge."""
    today = datetime.now(
        ZoneInfo(config.USER_TZ)
    ).date()
    logging.info(
        "Nightly replan (Nudge) starting for %s (dry_run=%s)",
        today,
        dry_run,
    )
    with NudgeClient(
        config.NUDGE_URL, config.NUDGE_API_TOKEN,
    ) as client:
        overdue = select_nudge_overdue(
            client.open_items(), today, IGNORE_TASK_TAG,
        )
        logging.info(
            "Found %d overdue task(s).", len(overdue),
        )
        if not overdue:
            logging.info("Nothing to reschedule.")
            return []

        if not dry_run:
            deferrals.record_overdue_today(
                {i.id for i in overdue}, today,
            )

        capacity = _parse_capacity_from_rules(
            rules.read_rules(),
            fallback=config.NIGHTLY_DEFAULT_CAPACITY_HOURS,
        )
        logging.info(
            "Planning against %.1f hr/week capacity.", capacity,
        )
        placements = plan_nightly_nudge(
            overdue,
            today=today,
            capacity_hours=capacity,
            default_task_hours=config.NIGHTLY_DEFAULT_TASK_HOURS,
        )

        moves: list[tuple[str, str, date]] = []
        for item, day in placements:
            if dry_run:
                moves.append((item.id, item.title, day))
                logging.info(
                    "[DRY RUN] Would reschedule '%s' -> %s",
                    item.title,
                    day,
                )
                continue
            try:
                # Keep the time of day; Nudge keeps the repeat rule.
                client.reschedule(item.id, day, item.due_time)
            except Exception:
                logging.exception(
                    "Failed to reschedule '%s' (%s)",
                    item.title,
                    item.id,
                )
                continue
            moves.append((item.id, item.title, day))
            logging.info(
                "Rescheduled '%s' -> %s", item.title, day,
            )

    logging.info(
        "Nightly replan complete: %d task(s) moved.",
        len(moves),
    )
    return moves


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="planning-agent-nightly",
        description=(
            "Reschedule overdue tasks forward,"
            " spreading them across upcoming days."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Print planned changes without writing"
            " to Nudge or Todoist."
        ),
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser


async def run_nightly(
    dry_run: bool = False,
) -> list[tuple[str, str, date]]:
    """Run the nightly replan.

    Returns a list of (task_id, content, target_day) for tasks
    that were (or would be) rescheduled.
    """
    if config.NUDGE_API_TOKEN:
        return await asyncio.to_thread(_run_nightly_nudge, dry_run)

    if not config.TODOIST_API_KEY:
        logging.error(
            "Neither NUDGE_API_TOKEN nor TODOIST_API_KEY is set."
        )
        sys.exit(1)

    api = TodoistAPI(config.TODOIST_API_KEY)
    today = datetime.now(
        ZoneInfo(config.USER_TZ)
    ).date()

    logging.info(
        "Nightly replan starting for %s (dry_run=%s)",
        today,
        dry_run,
    )

    overdue = fetch_overdue_tasks(
        api, today, IGNORE_TASK_TAG,
    )
    logging.info(
        "Found %d overdue task(s).", len(overdue),
    )

    if not overdue:
        logging.info("Nothing to reschedule.")
        return []

    # Record overdue appearances before doing any writes —
    # even if the replan crashes mid-loop, the deferral
    # signal for tonight is captured. Skip in dry-run so
    # preview runs don't artificially age tasks.
    if not dry_run:
        deferrals.record_overdue_today(
            {t.id for t in overdue}, today,
        )

    capacity = _parse_capacity_from_rules(
        rules.read_rules(),
        fallback=config.NIGHTLY_DEFAULT_CAPACITY_HOURS,
    )
    logging.info(
        "Planning against %.1f hr/week capacity.", capacity,
    )

    placements = plan_nightly(
        overdue,
        today=today,
        capacity_hours=capacity,
        default_task_hours=config.NIGHTLY_DEFAULT_TASK_HOURS,
    )

    planned_moves: list[tuple[str, str, date]] = []
    for task, day in placements:
        if dry_run:
            planned_moves.append((task.id, task.content, day))
            logging.info(
                "[DRY RUN] Would reschedule '%s' -> %s",
                task.content,
                day,
            )
            continue
        try:
            reschedule_task(api, task, day)
        except Exception:
            # One bad task should not abort the whole night.
            logging.exception(
                "Failed to reschedule '%s' (%s)",
                task.content,
                task.id,
            )
            continue
        planned_moves.append((task.id, task.content, day))
        logging.info(
            "Rescheduled '%s' -> %s", task.content, day,
        )

    logging.info(
        "Nightly replan complete: %d task(s) moved.",
        len(planned_moves),
    )
    return planned_moves


def main(
    argv: list[str] | None = None,
) -> None:
    """Synchronous CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)

    level = (
        logging.DEBUG
        if args.verbose
        else logging.INFO
    )
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    asyncio.run(run_nightly(dry_run=args.dry_run))


if __name__ == "__main__":
    main()
