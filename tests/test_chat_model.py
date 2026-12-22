"""What the chat agents send to the model, and what the user sees of
its replies. All data is invented."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from anthropic import AsyncAnthropic
from anthropic.types.beta import (
    BetaMessage,
    BetaTextBlock,
    BetaThinkingBlock,
    BetaToolUseBlock,
    BetaUsage,
)
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.providers.anthropic import AnthropicProvider

from planning_agent.chat_model import VisibleText
from planning_agent.context import PlanningContext
from planning_agent.reschedule_guard import (
    EXPLAIN_FIRST,
    refuse_reschedule,
    too_many,
)


def _context() -> PlanningContext:
    return PlanningContext(
        is_lazy=False,
        values_doc="",
        recent_conversations=[],
        todoist_snapshot="",
        calendar_snapshot="",
        current_datetime="Sunday",
        day_type="weekend",
        inbox_project="",
        n_overdue=0,
        n_upcoming=0,
        n_conversations=0,
        fuzzy_due_soon="",
    )


def _without_cache_marks(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: _without_cache_marks(v)
            for k, v in value.items()  # pyright: ignore[reportUnknownVariableType]
            if k != "cache_control"
        }
    if isinstance(value, list):
        return [_without_cache_marks(v) for v in value]  # pyright: ignore[reportUnknownVariableType]
    return value


@pytest.mark.anyio
async def test_requests_ask_for_updates_and_only_append(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Opus 5.6 rejects a conversation whose system prompt, tools or
    earlier messages changed after a thinking block was made."""
    from planning_agent.sunday_review import create_sunday_agent

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    replies: list[list[Any]] = [
        [
            BetaThinkingBlock(
                type="thinking", thinking="", signature="sig-1",
            ),
            BetaThinkingBlock(
                type="thinking",
                thinking="First I read your rules.",
                signature="sig-2",
            ),
            BetaToolUseBlock(
                type="tool_use", id="t1", name="get_rules", input={},
            ),
        ],
        [BetaTextBlock(type="text", text="One.")],
        [BetaTextBlock(type="text", text="Two.")],
    ]
    sent: list[dict[str, Any]] = []

    async def fake_create(**kwargs: Any) -> BetaMessage:
        sent.append(_without_cache_marks(kwargs))
        content = replies[len(sent) - 1]
        return BetaMessage(
            id="msg",
            type="message",
            role="assistant",
            model="claude-opus-5-6",
            content=content,
            stop_reason=(
                "tool_use" if len(content) > 1 else "end_turn"
            ),
            usage=BetaUsage(input_tokens=1, output_tokens=1),
        )

    client = AsyncAnthropic(api_key="test")
    model = AnthropicModel(
        "claude-opus-5-6",
        provider=AnthropicProvider(anthropic_client=client),
    )
    with (
        patch.object(client.beta.messages, "create", fake_create),
        patch("planning_agent.agent.NUDGE_API_TOKEN", ""),
    ):
        agent = create_sunday_agent()
        first = await agent.run("Plan", deps=_context(), model=model)
        await agent.run(
            "Go on",
            deps=_context(),
            model=model,
            message_history=first.all_messages(),
        )

    assert len(sent) == 3
    for request in sent:
        assert request["thinking"] == {
            "type": "adaptive", "display": "updates",
        }
        assert (
            "thinking-display-updates-2026-08-18" in request["betas"]
        )
        assert not isinstance(request.get("tool_choice"), dict) or (
            request["tool_choice"]["type"] == "auto"
        )
    for before, after in zip(sent, sent[1:]):
        assert after["system"] == before["system"]
        assert after["tools"] == before["tools"]
        n = len(before["messages"])
        assert after["messages"][:n] == before["messages"]
    # Both thinking blocks go back, the empty one too.
    assert [
        b["signature"] for b in sent[1]["messages"][1]["content"]
        if b["type"] == "thinking"
    ] == ["sig-1", "sig-2"]


def test_visible_text_shows_updates_and_reply() -> None:
    visible = VisibleText()
    events: list[Any] = [
        PartStartEvent(index=0, part=ThinkingPart("")),
        PartStartEvent(index=1, part=ThinkingPart("")),
        PartDeltaEvent(
            index=1, delta=ThinkingPartDelta(content_delta="Oldest "),
        ),
        PartDeltaEvent(
            index=1, delta=ThinkingPartDelta(content_delta="first."),
        ),
        PartDeltaEvent(
            index=1, delta=ThinkingPartDelta(signature_delta="s"),
        ),
        PartStartEvent(index=2, part=TextPart("")),
        PartDeltaEvent(
            index=2, delta=TextPartDelta(content_delta="Shall I?"),
        ),
        PartStartEvent(index=3, part=ToolCallPart("get_rules")),
    ]
    assert [t for e in events if (t := visible.feed(e))] == [
        "Oldest ", "first.", "\n\nShall I?",
    ]


@pytest.mark.parametrize(
    "part", [TextPart("I suggest"), ThinkingPart("I suggest")],
)
def test_reschedule_allowed_once_the_agent_has_spoken(
    part: TextPart | ThinkingPart,
) -> None:
    assert refuse_reschedule(1, [ModelResponse(parts=[part])]) is None


def test_agent_is_sent_back_to_explain_only_once() -> None:
    silent = ModelResponse(
        parts=[ThinkingPart(""), ToolCallPart("reschedule_tasks")]
    )
    messages: list[ModelMessage] = [silent]
    assert refuse_reschedule(1, messages) == EXPLAIN_FIRST
    messages += [
        ModelRequest(parts=[ToolReturnPart(
            tool_name="reschedule_tasks",
            content=EXPLAIN_FIRST,
            tool_call_id="t1",
        )]),
        silent,
    ]
    assert refuse_reschedule(1, messages) is None


def test_each_group_needs_its_own_explanation() -> None:
    def result(content: str) -> ModelRequest:
        return ModelRequest(parts=[ToolReturnPart(
            tool_name="reschedule_tasks",
            content=content,
            tool_call_id="t1",
        )])

    call = ToolCallPart("reschedule_tasks")
    silent = ModelResponse(parts=[call])
    spoken = ModelResponse(parts=[TextPart("These two next?"), call])
    messages: list[ModelMessage] = [
        silent, result(EXPLAIN_FIRST), spoken, result("Moved."), silent,
    ]
    assert refuse_reschedule(1, messages) == EXPLAIN_FIRST
    # A proposal the user answered in words counts for the next call.
    messages[-1:] = [
        ModelResponse(parts=[TextPart("Shall I move these?")]),
        ModelRequest(parts=[UserPromptPart("yes")]),
        silent,
    ]
    assert refuse_reschedule(1, messages) is None
    # So does one whose first call was refused for its size.
    messages += [result(too_many(9)), silent]
    assert refuse_reschedule(1, messages) is None
