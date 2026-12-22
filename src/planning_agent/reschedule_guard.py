"""Limits on ``reschedule_tasks`` in chat, whichever task backend
serves it: small groups, and none before the agent has said
something about it."""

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
    "Error: nothing was moved. The user has read nothing from you"
    " about this move and cannot judge it. Write what you propose and"
    " why, then call reschedule_tasks again."
)


def too_many(count: int) -> str:
    return (
        f"Error: nothing was moved. {count} tasks is too many for one"
        f" approval; the limit is {MAX_GROUP}. Move one group of"
        f" {MAX_GROUP} or fewer, and talk the next one through with"
        " the user before you move it."
    )


def _since_last_group(
    messages: Sequence[ModelMessage],
) -> Sequence[ModelMessage]:
    """The messages after the last group that got past this guard:
    words about that group say nothing about the next one."""
    for i in range(len(messages) - 1, -1, -1):
        for part in messages[i].parts:
            if (
                isinstance(part, ToolReturnPart)
                and part.tool_name == "reschedule_tasks"
                and not _is_refusal(part.content)
            ):
                return messages[i + 1:]
    return messages


def _is_refusal(content: object) -> bool:
    return isinstance(content, str) and (
        content == NO_TASKS
        or content.startswith("Error: nothing was moved.")
    )


def _agent_has_spoken(messages: Sequence[ModelMessage]) -> bool:
    """Whether the user has read anything in *messages*. Text before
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
    recent = _since_last_group(messages)
    if not _agent_has_spoken(recent) and not _already_told(recent):
        return EXPLAIN_FIRST
    return None
