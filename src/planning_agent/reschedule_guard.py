"""Limits on ``reschedule_tasks`` in chat, whichever task backend
serves it: small groups, and never before the agent has said
anything."""

from __future__ import annotations

from collections.abc import Sequence

from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolReturnPart,
)

# The most tasks one call may move, so that each approval covers a
# group the user can judge.
MAX_GROUP = 8

NO_TASKS = (
    "Error: reschedule_tasks got no tasks. Pass `tasks`, a list of"
    " {task_id, date, time?}. If the list is long, send it in"
    f" groups of {MAX_GROUP} or fewer."
)

EXPLAIN_FIRST = (
    "Error: nothing was moved. The user has not seen a word from you"
    " yet and cannot judge this move. Write what you propose and why,"
    " then call reschedule_tasks again."
)


def too_many(count: int) -> str:
    return (
        f"Error: nothing was moved. {count} tasks is too many for one"
        f" approval; the limit is {MAX_GROUP}. Move one group of"
        f" {MAX_GROUP} or fewer, and talk the next one through with"
        " the user before you move it."
    )


def _agent_has_spoken(messages: Sequence[ModelMessage]) -> bool:
    """Whether the user has read anything from the agent. Text before
    a tool call may arrive as a thinking part; the chat asks for
    those updates only, so one with text was shown."""
    return any(
        isinstance(part, (TextPart, ThinkingPart))
        and part.content.strip()
        for message in messages
        if isinstance(message, ModelResponse)
        for part in message.parts
    )


def _already_told(messages: Sequence[ModelMessage]) -> bool:
    """An update can come back empty even when the agent wrote one,
    so it is sent back to explain itself once, never in a loop."""
    return any(
        isinstance(part, ToolReturnPart)
        and part.content == EXPLAIN_FIRST
        for message in messages
        for part in message.parts
    )


def refuse_reschedule(
    count: int,
    messages: Sequence[ModelMessage],
) -> str | None:
    """Why a move of *count* tasks must not reach the user as an
    approval prompt, or None when it may."""
    if count == 0:
        return NO_TASKS
    if count > MAX_GROUP:
        return too_many(count)
    if not _agent_has_spoken(messages) and not _already_told(messages):
        return EXPLAIN_FIRST
    return None
