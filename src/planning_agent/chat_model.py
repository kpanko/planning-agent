"""Model settings the chat agents share, and the text of a reply
that the user should see."""

from __future__ import annotations

from typing import Any, cast

from pydantic_ai.messages import (
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
)
from pydantic_ai.models.anthropic import AnthropicModelSettings

from .config import MAX_OUTPUT_TOKENS


def chat_model_settings() -> AnthropicModelSettings:
    return AnthropicModelSettings(
        anthropic_cache_instructions=True,
        anthropic_cache_messages=True,
        # Opus 5.5 and 5.6 default to medium; keep the depth we had
        # on Opus 4.6, whose default was high.
        anthropic_effort="high",
        # What the model writes before a tool call can come back as
        # a thinking block, empty unless asked for. "updates" returns
        # that text and still hides the reasoning. The installed SDK's
        # types do not know the value yet.
        anthropic_thinking=cast(
            Any, {"type": "adaptive", "display": "updates"},
        ),
        anthropic_betas=["thinking-display-updates-2026-08-18"],
        # The default (4096) counts thinking too: a long
        # reschedule list could be cut off, and its call sent
        # with no tasks at all.
        max_tokens=MAX_OUTPUT_TOKENS,
    )


class VisibleText:
    """Picks the text to show out of a reply's stream events: the
    reply itself, and the updates written before a tool call. A
    blank line separates one part from the next."""

    def __init__(self) -> None:
        self._shown = False
        self._break = False

    def feed(self, event: Any) -> str:
        """The text this event adds, or an empty string."""
        text: str | None = None
        if isinstance(event, PartStartEvent):
            self._break = self._shown
            if isinstance(event.part, (TextPart, ThinkingPart)):
                text = event.part.content
        elif isinstance(event, PartDeltaEvent) and isinstance(
            event.delta, (TextPartDelta, ThinkingPartDelta)
        ):
            text = event.delta.content_delta
        if not text:
            return ""
        if self._break:
            text = "\n\n" + text
            self._break = False
        self._shown = True
        return text
