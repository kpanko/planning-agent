"""Planning Context MCP Server — Phase 1.

Provides tools for managing values, memories, and conversation history
used by the AI planning agent.
"""

import json
import logging
import sys
from fastmcp import FastMCP
from mcp.types import ToolAnnotations

from . import (
    conversations,
    fuzzy_recurring,
    observations,
    rules,
    values,
)
from .storage import get_data_dir

logger = logging.getLogger("planning-context")


def _setup_logging() -> None:
    """Configure logging to stderr and a file in the data directory."""
    logger.setLevel(logging.DEBUG)

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    # stderr — captured by most MCP hosts (e.g. Claude Code)
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.INFO)
    stderr_handler.setFormatter(fmt)
    logger.addHandler(stderr_handler)

    # Rotating log file for post-mortem debugging
    try:
        log_path = get_data_dir() / "server.log"
        from logging.handlers import RotatingFileHandler

        file_handler = RotatingFileHandler(
            log_path, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
        )
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(fmt)
        logger.addHandler(file_handler)
    except Exception:
        logger.warning("Could not set up file logging", exc_info=True)


server = FastMCP("planning-context")

# Lets a client ask the user before the other tools, which write.
_READ_ONLY = ToolAnnotations(readOnlyHint=True)

_REFUSED_EMPTY = (
    "Error: nothing was saved. The new content is empty and would"
    " erase the document. Send the whole document with your change"
    " made."
)


# --- Values tools ---


@server.tool(annotations=_READ_ONLY)
async def get_values_doc() -> str:
    """Get the user's current values and priorities document.

    This is a system-maintained summary of what matters to the user,
    generated through conversations. Returns markdown text.
    """
    logger.debug("Tool called: get_values_doc")
    content = values.read_values()
    if not content.strip():
        return "(No values document yet — will be created during onboarding.)"
    logger.debug("get_values_doc returning %d chars", len(content))
    return content


@server.tool()
async def update_values_doc(content: str) -> str:
    """Update the user's values and priorities document.

    Called after conversations that reveal new or changed priorities.
    Content should be markdown text.
    """
    logger.debug("Tool called: update_values_doc (%d chars)", len(content))
    if not content.strip() and values.read_values().strip():
        return _REFUSED_EMPTY
    return values.write_values(content)


# --- Rules tools ---


@server.tool(annotations=_READ_ONLY)
async def get_rules() -> str:
    """Get the user's current rules document.

    Rules are load-bearing facts and constraints that drive
    scheduling decisions. Returns markdown text.
    """
    logger.debug("Tool called: get_rules")
    content = rules.read_rules()
    if not content.strip():
        return "(No rules yet — rules.md is empty.)"
    return content


@server.tool()
async def update_rules(content: str) -> str:
    """Replace the rules document with new content.

    Called when the user states or approves a new rule, or
    promotes a soft observation to a rule.
    """
    logger.debug(
        "Tool called: update_rules (%d chars)", len(content)
    )
    if not content.strip() and rules.read_rules().strip():
        return _REFUSED_EMPTY
    return rules.write_rules(content)


# --- Observations tools ---


@server.tool(annotations=_READ_ONLY)
async def get_observations() -> str:
    """Get the user's current observations document.

    Observations are soft inferences. Returns markdown text.
    """
    logger.debug("Tool called: get_observations")
    content = observations.read_observations()
    if not content.strip():
        return (
            "(No observations yet — observations.md is empty.)"
        )
    return content


@server.tool()
async def update_observations(content: str) -> str:
    """Replace the observations document with new content.

    Called by the extraction pipeline or by the planning
    agent when an observation is added, refined, or removed.
    """
    logger.debug(
        "Tool called: update_observations (%d chars)",
        len(content),
    )
    if not content.strip() and observations.read_observations().strip():
        return _REFUSED_EMPTY
    return observations.write_observations(content)


# --- Conversation tools ---


@server.tool()
async def save_conversation_summary(summary: str) -> str:
    """Save a summary of today's conversation for future reference.

    Called at the end of each conversation. Summary should capture
    key decisions, suggestions made, tasks discussed, and mood/energy.
    """
    logger.debug(
        "Tool called: save_conversation_summary (%d chars)", len(summary)
    )
    return conversations.save_summary(summary)


@server.tool(annotations=_READ_ONLY)
async def get_recent_conversations(count: int = 3) -> str:
    """Get summaries of the most recent conversations.

    Used to provide continuity between sessions.
    """
    logger.debug("Tool called: get_recent_conversations count=%d", count)
    recent = conversations.get_recent(count)
    if not recent:
        return "(No conversation history yet.)"
    logger.debug("get_recent_conversations returning %d records", len(recent))
    return json.dumps(recent, indent=2, ensure_ascii=False)


# --- Fuzzy recurring tools ---


@server.tool()
async def add_fuzzy_recurring_task(
    name: str,
    interval_days: int,
    seasonal_constraints: list[str] | None = None,
    notes: str | None = None,
) -> str:
    """Add a new fuzzy recurring maintenance task.

    interval_days: approximate recurrence in days.
    seasonal_constraints: e.g. ["not_winter"].
    """
    logger.debug(
        "Tool called: add_fuzzy_recurring_task name=%s", name
    )
    t = fuzzy_recurring.add_fuzzy_recurring(
        name,
        interval_days,
        seasonal_constraints,
        notes,
    )
    return f"Fuzzy recurring task added: {t['id']} — {t['name']}"


@server.tool(annotations=_READ_ONLY)
async def get_fuzzy_recurring_task(task_id: str) -> str:
    """Get a fuzzy recurring task by ID.

    Returns JSON of the task record, or a not-found message.
    """
    logger.debug(
        "Tool called: get_fuzzy_recurring_task id=%s", task_id
    )
    t = fuzzy_recurring.get_fuzzy_recurring(task_id)
    if t is None:
        return f"Fuzzy recurring task {task_id} not found."
    return json.dumps(t, indent=2, ensure_ascii=False)


@server.tool()
async def update_fuzzy_last_done(
    task_id: str,
    date_str: str,
) -> str:
    """Mark a fuzzy recurring task as done on a date.

    date_str: ISO date "YYYY-MM-DD".
    """
    logger.debug(
        "Tool called: update_fuzzy_last_done id=%s date=%s",
        task_id,
        date_str,
    )
    t = fuzzy_recurring.update_last_done(task_id, date_str)
    if t is None:
        return f"Fuzzy recurring task {task_id} not found."
    return (
        f"Fuzzy recurring task {task_id} ({t['name']})"
        f" marked done on {date_str}."
    )


@server.tool()
async def remove_fuzzy_recurring_task(task_id: str) -> str:
    """Remove a fuzzy recurring task by ID."""
    logger.debug(
        "Tool called: remove_fuzzy_recurring_task id=%s", task_id
    )
    removed = fuzzy_recurring.remove_fuzzy_recurring(task_id)
    if not removed:
        return f"Fuzzy recurring task {task_id} not found."
    return f"Fuzzy recurring task {task_id} removed."


@server.tool(annotations=_READ_ONLY)
async def get_due_soon_fuzzy(days_ahead: int = 14) -> str:
    """Get fuzzy recurring tasks due within days_ahead days.

    Returns formatted list, or a message if none are due.
    """
    logger.debug(
        "Tool called: get_due_soon_fuzzy days_ahead=%d", days_ahead
    )
    tasks = fuzzy_recurring.get_due_soon(days_ahead)
    if not tasks:
        return (
            f"(none due in the next {days_ahead} days)"
        )
    lines: list[str] = []
    for t in tasks:
        last = t.get("last_done") or "never done"
        lines.append(
            f"- {t['id']}: {t['name']}"
            f" (every {t['interval_days']} days,"
            f" last done {last})"
        )
    return "\n".join(lines)


def main() -> None:
    _setup_logging()
    logger.info("Starting planning-context MCP server")
    try:
        server.run(transport="stdio")
    except KeyboardInterrupt:
        logger.info("Server stopped by keyboard interrupt")
    except Exception:
        logger.critical("Server crashed", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
