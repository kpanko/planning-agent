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
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from pydantic_ai import Agent, RunContext
from pydantic_ai.mcp import CallToolFunc, MCPToolset, MCPToolsetClient, ToolResult

if TYPE_CHECKING:
    from .context import PlanningContext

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

CANCELLED = "Cancelled by user."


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
        del ctx
        detail = describe_call(name, args)
        if name not in READ_ONLY_TOOLS:
            if not await confirm(name, detail):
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
        **kwargs,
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
    ) -> MCPToolset[Any]:
        del ctx
        return build_nudge_toolset(
            confirm,
            debug_fn,
            client=mcp_url(base_url),
            token=token,
        )
