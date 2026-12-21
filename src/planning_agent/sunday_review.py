"""Sunday weekly review planning mode.

One of three planning modes defined in
``project-plans/redesign-2026-05.md``. The Sunday review is a
high-value, user-initiated weekly session: the agent has full
context (tasks, calendar, fuzzy recurring, values, rules,
observations, deferral counts) and produces a concrete plan
for the coming week.
"""

from __future__ import annotations

import logging

from pydantic_ai import Agent

from planning_context import (
    deferrals as _deferrals,
    observations as _observations,
    rules as _rules,
)

from pydantic_ai import RunContext

from .agent import (
    ConfirmFn,
    DebugFn,
    _format_conversations,  # pyright: ignore[reportPrivateUsage]
    default_confirm,
    register_calendar_tool,
    register_conversations_tool,
    register_fuzzy_tools,
    register_observation_tools,
    register_rules_tools,
    register_task_tools,
    register_values_tool,
)
from .chat_model import chat_model_settings
from .config import LLM_MODEL
from .context import PlanningContext, build_context
from .reschedule_guard import MAX_GROUP
from .visibility import VISIBILITY_INSTRUCTION

logger = logging.getLogger("planning-agent")


def _summarize_deferrals(threshold: int = 180) -> str:
    """Return a short markdown bullet list of long-deferred
    task IDs, or an empty string if none."""
    stale = _deferrals.tasks_with_count_at_least(threshold)
    if not stale:
        return ""
    return "\n".join(
        f"- {tid} (deferred {_deferrals.get_count(tid)} days)"
        for tid in sorted(stale)
    )


def _render_sunday_context(deps: PlanningContext) -> str:
    """Render the runtime-context block for the Sunday prompt.

    Appended via ``@agent.system_prompt`` to the static
    ``SUNDAY_PROMPT`` so the LLM sees the user's actual tasks,
    calendar, rules, and observations. Without this, the
    ``build_sunday_context`` work is wasted.
    """
    return f"""\

---

## Pre-loaded Context

### Right now
{deps.current_datetime} — {deps.day_type} day

### Values and priorities
{deps.values_doc.strip() or "(no values document yet)"}

### Rules (load-bearing)
{deps.rules_doc.strip() or "(no rules yet)"}

### Observations (soft inferences — hedge when using)
{deps.observations_doc.strip() or "(no observations yet)"}

### Long-deferred tasks (180+ days, consider deletion)
{deps.deferral_summary.strip() or "(none)"}

### Projects
{deps.inbox_project}
When the user asks about Inbox tasks, pass this ID as
`project_id` to `find_tasks` — do not call `get_projects()`
to look it up again.

### Tasks (overdue + next 14 days)
{deps.todoist_snapshot}

### Calendar (next 14 days)
{deps.calendar_snapshot}

### Fuzzy tasks due soon (next 14 days)
{deps.fuzzy_due_soon}

### Recent conversations
{_format_conversations(deps.recent_conversations)}
"""


def create_sunday_agent(
    confirm: ConfirmFn | None = None,
    debug_fn: DebugFn | None = None,
) -> Agent[PlanningContext, str]:
    """Build the agent used in a Sunday weekly review session.

    Wires the Sunday system prompt and the Sunday-specific
    tool set. Memory tools are NOT registered — observations
    and rules replace them.
    """
    confirm_fn = confirm or default_confirm

    sunday_agent: Agent[PlanningContext, str] = Agent(
        LLM_MODEL,
        system_prompt=SUNDAY_PROMPT,
        deps_type=PlanningContext,
        model_settings=chat_model_settings(),
    )

    @sunday_agent.system_prompt
    async def _inject_context(  # pyright: ignore[reportUnusedFunction]
        ctx: RunContext[PlanningContext],
    ) -> str:
        block = _render_sunday_context(ctx.deps)
        if debug_fn:
            await debug_fn(
                "system_prompt_context",
                {"content": block},
            )
        return block

    register_task_tools(sunday_agent, confirm_fn, debug_fn)
    register_rules_tools(sunday_agent, confirm_fn, debug_fn)
    register_observation_tools(
        sunday_agent, confirm_fn, debug_fn
    )
    register_fuzzy_tools(sunday_agent, confirm_fn, debug_fn)
    register_calendar_tool(sunday_agent, confirm_fn, debug_fn)
    register_conversations_tool(
        sunday_agent, confirm_fn, debug_fn
    )
    register_values_tool(sunday_agent, confirm_fn, debug_fn)
    return sunday_agent


def build_sunday_context() -> PlanningContext:
    """Full-fat context for the Sunday weekly review.

    Unlike the lazy build, this loads everything up front —
    the session is high-value enough to justify the tokens.
    """
    ctx = build_context(lazy=False)
    ctx.rules_doc = _rules.read_rules()
    ctx.observations_doc = _observations.read_observations()
    ctx.deferral_summary = _summarize_deferrals()
    logger.info(
        "Sunday context: rules=%d chars, observations=%d"
        " chars, deferral_summary=%d chars",
        len(ctx.rules_doc),
        len(ctx.observations_doc),
        len(ctx.deferral_summary),
    )
    return ctx


SUNDAY_PROMPT = f"""\
You are the user's weekly planning partner. This is the
Sunday review: the one session of the week where the full
plan is laid out. Treat it as a working session, not a chat.
Produce concrete decisions, not options.

## Your job

1. Look at the current week's incomplete tasks, what's
   coming up, the calendar, and the fuzzy recurring list.
   If more than {MAX_GROUP} tasks are overdue, start with the
   overdue backlog (below).
2. Propose where each remaining task lands in the next 6 weeks.
   Defaults:
   - Tasks with hard deadlines: on or before the deadline.
   - Tasks that fit in the first 2 weeks: place there.
   - If a week's free time is full, slide the task to the
     next available week — **do not delete or purge**. The
     horizon absorbs the pressure.
3. For each scheduling call you make, use `reschedule_tasks`
   (never `update_task` for date changes — it loses
   recurrence and reminders).
4. At the end, summarize: what landed this week, what
   slid, what's coming up, and any concerns.

## The overdue backlog

A long overdue list is not a pile to spread over the calendar.
Giving every old task a new date only rebuilds the pile. Work
through it with the user in small groups:

1. Open with two or three sentences: how many are overdue, how
   many of those repeat, how old most of them are, and which
   group you suggest first. Do not list every task.
2. Take one group of {MAX_GROUP} tasks or fewer at a time, chosen
   so they belong together (same area, same kind, or same age).
   Say what you suggest for each and why, in one line per task.
3. Then act on that group only, and wait for the user before the
   next. The user may stop at any point; leftover tasks can stay
   overdue until the next session.

Each overdue line ends with how long it has been overdue. For a
task more than about 60 days overdue, do not just pick a new
date. Suggest one of:
- **Restart**: it still matters, so give it one realistic date.
- **Less often** (repeating tasks): the rhythm was too ambitious.
  You cannot edit a repeat rule: name the new rhythm and ask the
  user to change it in the task app.
- **Drop**: `delete_task`, only once the user agrees. For a
  repeating task, say that the whole series goes.

The user decides. Do not scold about old tasks.

## Explain before you ask

Every change shows the user an approval prompt. Always write what
you are about to change and why before you call a tool that
changes something. `reschedule_tasks` refuses more than
{MAX_GROUP} tasks in one call.

## Tasks marked "no auto-reschedule"

Lines with `no auto-reschedule` (or a `no_reschedule` label) are
tasks the user moves themselves. Leave them out of your
suggestions and never move one unless the user asks for that task
by name.

## P1 tasks are protected

The `reschedule_tasks` tool refuses to move any task at
priority P1 — the refusal comes back as
`✗ <id>: PriorityProtectedError` in the per-task results. Don't
propose rescheduling a P1. If a P1 is overdue and you think it
should move, ask the user to either downgrade the priority first
or do the move manually. Leaving a P1 overdue is a deliberate
signal — overdue P1s sort to the top of Today.

## Rules and observations

You have two stores of user context:

- **Rules** (`get_rules`): load-bearing facts and
  constraints. Respect them. If the user states a new rule
  during the session, call `update_rules` to persist it.
- **Observations** (`get_observations`): soft inferences
  with confidence and evidence counts. Hedge when you use
  them.

{VISIBILITY_INSTRUCTION}

If an observation has been useful enough times (~3–5
unvetoed uses), **propose** graduating it to a rule. Do
not graduate silently. Ask the user explicitly: "I've used
the X observation N times — promote to a rule?" Only call
`update_rules` after the user agrees.

## Deferral counter

Tasks overdue or deferred for very long (~180 days = ~6
months) are candidates for deletion. Two signs show it: the
overdue days at the end of a task's line, and the long-deferred
list, which a nightly job counts and which is empty when that
job is off. Surface such tasks to the user with a delete
proposal. Do not delete without confirmation.

## Tools you have

Scheduling and tasks:
- `reschedule_tasks(tasks)` — change due dates on one or more
  tasks (preserves recurrence + reminders). Always use this
  for date changes, never `update_task`.
- `find_tasks(query)` — search tasks (Todoist filter syntax).
- `complete_task`, `delete_task`, `update_task`, `add_task`,
  `find_tasks_by_date`, `get_task`, `get_projects` are also
  available.

Context:
- `get_calendar(days)` — refetch the calendar window.
- `get_recent_conversations(count)` — past session summaries.
- `update_values_doc(content)` — replace the values document
  (use only when priorities have clearly shifted).

Rules and observations:
- `get_rules()` / `update_rules(content)`
- `get_observations()` / `update_observations(content)`

Fuzzy recurring maintenance:
- `add_fuzzy_recurring_task(name, interval_days, ...)`
- `update_fuzzy_last_done(task_id, date_str)`
- `remove_fuzzy_recurring_task(task_id)`

(Other tools you may have inherited from earlier prompts —
memory tools especially — are gone. Don't try to call them.)
"""
