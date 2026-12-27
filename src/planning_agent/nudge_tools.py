"""Task tools served by Nudge's MCP server.

Nudge's ``/mcp`` endpoint serves the nine tools planning-agent's
Todoist tools offered, under the same names and parameters, with
results in the same text format. This module connects the agent to
it with PydanticAI's ``MCPToolset`` and wraps every call so that
writes still ask the user first and the debug panel still sees each
call, as the in-process Todoist tools did.
"""

from __future__ import annotations

import traceback as _traceback
from typing import TYPE_CHECKING, Any, Awaitable, Callable, cast

from pydantic_ai import Agent, RunContext
from pydantic_ai.mcp import CallToolFunc, MCPToolset, MCPToolsetClient, ToolResult

from pydantic_ai.toolsets import AbstractToolset

from .reschedule_guard import refuse_reschedule

if TYPE_CHECKING:
    from .context import PlanningContext

# Nudge's machine sleeps when idle, and the first request waits for
# it to start; the default of 5 seconds can be too short.
CONNECT_TIMEOUT_SECONDS = 30

ConfirmFn = Callable[[str, str], Awaitable[bool]]
DebugFn = Callable[[str, dict[str, Any]], Awaitable[None]]

# Tools that only read. Every other tool, including any the server
# adds later, asks the user before it runs.
READ_ONLY_TOOLS = frozenset({
    "get_task",
    "find_tasks",
    "find_tasks_by_date",
    "get_projects",
})

# Nudge offers its planning guide to other Claude clients. The prompts
# here already say how to plan, so the agent does not see it.
HIDDEN_TOOLS = frozenset({"get_planning_guide"})

CANCELLED = "Cancelled by user."

# How many task titles a confirm prompt looks up, at most.
_MAX_LOOKUPS = 25


def mcp_url(base_url: str) -> str:
    return base_url.rstrip("/") + "/mcp"


def describe_call(name: str, args: dict[str, Any]) -> str:
    """The short text shown with a confirm prompt and in the debug
    panel, as the Todoist tools showed it."""
    if name == "reschedule_tasks":
        return repr(args.get("tasks", []))
    if name in ("complete_task", "delete_task", "get_task"):
        return str(args.get("task_id", ""))
    if name == "update_task":
        detail = str(args.get("task_id", ""))
        if args.get("project_id"):
            detail += f" -> project {args['project_id']}"
        return detail
    if name == "add_task":
        detail = f'"{args.get("content", "")}"'
        if args.get("due_string"):
            detail += f" due={args['due_string']}"
        return detail
    if name == "find_tasks":
        parts: list[str] = []
        if args.get("query"):
            parts.append(f"query={args['query']!r}")
        if args.get("search"):
            parts.append(f"search={args['search']!r}")
        if args.get("project_id"):
            parts.append(f"project={args['project_id']}")
        if args.get("label"):
            parts.append(f"label={args['label']}")
        return ", ".join(parts)
    if name == "find_tasks_by_date":
        detail = str(args.get("start_date", ""))
        if args.get("end_date"):
            detail += f" to {args['end_date']}"
        return detail
    if name == "get_projects":
        return ""
    return repr(args)


def _title_from_line(line: str) -> str | None:
    """The title in a task line ``[id] Title | due: ...``."""
    if not line.startswith("[") or "] " not in line:
        return None
    rest = line.split("] ", 1)[1]
    # The title may hold " | " itself; the line's fields begin at
    # " | due: ", which every task line has.
    return rest.split(" | due: ", 1)[0].strip() or None


def _is_protected(line: str) -> bool:
    """Whether a task line carries "no auto-reschedule"."""
    fields = line.split("\n", 1)[0].rsplit(" | due: ", 1)[-1]
    return "no auto-reschedule" in fields.split(" | ")


async def _titles(
    call_tool: CallToolFunc,
    ids: list[str],
    *,
    flag_protected: bool = False,
) -> dict[str, str]:
    """Titles of the given tasks, read with ``get_task``; a task
    that cannot be read is left out. *flag_protected* notes the
    tasks marked "no auto-reschedule"."""
    titles: dict[str, str] = {}
    for task_id in ids[:_MAX_LOOKUPS]:
        try:
            result = await call_tool("get_task", {"task_id": task_id})
        except Exception:
            continue
        line = str(result).strip()
        title = _title_from_line(line)
        if title:
            if flag_protected and _is_protected(line):
                title += " (marked no auto-reschedule)"
            titles[task_id] = title
    return titles


def _change(field: str, value: Any) -> str:
    """One changed field of ``update_task``, with its new value
    unless that is too long for the prompt."""
    text = str(value)
    if len(text) > 60 or "\n" in text:
        return field
    return f"{field} = {text}"


async def describe_for_confirm(
    call_tool: CallToolFunc,
    name: str,
    args: dict[str, Any],
) -> str:
    """What the confirm prompt shows: the change in words, with the
    tasks' titles rather than their ids."""
    if name == "reschedule_tasks":
        raw = cast(list[object], args.get("tasks") or [])
        typed = [
            cast(dict[str, Any], e) for e in raw if isinstance(e, dict)
        ]
        titles = await _titles(
            call_tool,
            [str(e.get("task_id", "")) for e in typed],
            flag_protected=True,
        )
        lines: list[str] = []
        for e in typed:
            task_id = str(e.get("task_id", ""))
            when = str(e.get("date", ""))
            if e.get("time"):
                when += f" {e['time']}"
            lines.append(f"{titles.get(task_id, task_id)} → {when}")
        count = len(lines)
        head = f"Move {count} task{'s' if count != 1 else ''}:"
        return "\n".join([head, *lines])
    if name in ("complete_task", "delete_task", "update_task"):
        task_id = str(args.get("task_id", ""))
        title = (await _titles(call_tool, [task_id])).get(task_id)
        verb = {
            "complete_task": "Complete",
            "delete_task": "Delete",
            "update_task": "Change",
        }[name]
        detail = f'{verb} "{title}"' if title else f"{verb} {task_id}"
        if name == "update_task":
            changes = [
                _change(k, args[k]) for k in sorted(args)
                if k != "task_id" and args[k] is not None
            ]
            if changes:
                detail += ": " + ", ".join(changes)
        return detail
    if name == "add_task":
        return "Add " + describe_call(name, args)
    return describe_call(name, args)


def make_process_tool_call(
    confirm: ConfirmFn,
    debug_fn: DebugFn | None,
) -> Callable[
    [RunContext[Any], CallToolFunc, str, dict[str, Any]],
    Awaitable[ToolResult],
]:
    """Wrap each MCP tool call with a confirm prompt for writes and
    the debug events the in-process tools sent."""

    async def process(
        ctx: RunContext[Any],
        call_tool: CallToolFunc,
        name: str,
        args: dict[str, Any],
    ) -> ToolResult:
        if name == "reschedule_tasks":
            refusal = refuse_reschedule(
                len(args.get("tasks") or []), ctx.messages,
            )
            if refusal:
                return refusal
        detail = describe_call(name, args)
        if name not in READ_ONLY_TOOLS:
            if not await confirm(
                name, await describe_for_confirm(call_tool, name, args),
            ):
                return CANCELLED
        if debug_fn:
            await debug_fn(
                "tool_call", {"tool": name, "args": detail},
            )
        try:
            result = await call_tool(name, args)
        except Exception:
            if debug_fn:
                await debug_fn(
                    "exception",
                    {
                        "tool": name,
                        "traceback": _traceback.format_exc(),
                    },
                )
            raise
        if debug_fn:
            await debug_fn(
                "tool_result",
                {"tool": name, "result": str(result)},
            )
        return result

    return process


def build_nudge_toolset(
    confirm: ConfirmFn,
    debug_fn: DebugFn | None,
    *,
    client: MCPToolsetClient,
    token: str | None,
) -> MCPToolset[Any]:
    """An ``MCPToolset`` for Nudge's tools.

    *client* is the server's URL in production; tests pass an
    in-process FastMCP server and no token. A refusal from Nudge
    (an error result starting ``Error:``) reaches the model as a
    failed tool result, as the Todoist tools' error strings did,
    without using up the agent's retries.
    """
    kwargs: dict[str, Any] = {}
    if token:
        kwargs["auth"] = token
    return MCPToolset(
        client,
        tool_error_behavior="failed",
        process_tool_call=make_process_tool_call(confirm, debug_fn),
        init_timeout=CONNECT_TIMEOUT_SECONDS,
        **kwargs,
    )


def without_hidden_tools(
    toolset: AbstractToolset[Any],
) -> AbstractToolset[Any]:
    return toolset.filtered(
        lambda _ctx, tool: tool.name not in HIDDEN_TOOLS
    )


def register_nudge_tools(
    agent: Agent[PlanningContext, str],
    confirm: ConfirmFn,
    debug_fn: DebugFn | None,
    *,
    base_url: str,
    token: str,
) -> None:
    """Give the agent Nudge's task tools.

    A fresh toolset is built for each run, so each run opens its
    own connection to the (stateless) server and closes it when
    the run ends.
    """

    @agent.toolset(per_run_step=False, id="nudge")
    def _nudge(  # pyright: ignore[reportUnusedFunction]
        ctx: RunContext[PlanningContext],
    ) -> AbstractToolset[Any]:
        del ctx
        return without_hidden_tools(
            build_nudge_toolset(
                confirm,
                debug_fn,
                client=mcp_url(base_url),
                token=token,
            )
        )
