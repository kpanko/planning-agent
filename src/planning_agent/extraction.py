"""Post-conversation memory extraction (observations-based)."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from pydantic import BaseModel, Field
from pydantic_ai import Agent, NativeOutput
from pydantic_ai.messages import ModelResponse, TextPart, ThinkingPart
from pydantic_ai.models.anthropic import AnthropicModelSettings

from planning_context.conversations import save_summary
from planning_context.observations import write_observations
from planning_context.rules import write_rules

from .config import EXTRACTION_MODEL, MAX_OUTPUT_TOKENS

logger = logging.getLogger("planning-agent")


class ExtractionResult(BaseModel):
    """Structured output from the extraction agent."""

    observations_doc: str = Field(
        description=(
            "Full replacement contents for observations.md."
            " Markdown bullets, each with confidence and"
            " evidence count. Empty string to clear."
        ),
    )
    rules_doc_update: str | None = Field(
        default=None,
        description=(
            "Full replacement contents for rules.md, OR null"
            " for no change. Only set when the user has"
            " explicitly stated or approved a new rule."
        ),
    )
    conversation_summary: str = Field(
        description="Brief summary of the conversation",
    )


EXTRACTION_PROMPT = """\
You are a memory extraction agent. Analyze the conversation
above between the user and their planning agent. You see the
*current* contents of observations.md and rules.md in the
conversation context (the planning agent surfaces them). Your
job is to produce three outputs.

1. **observations_doc**: a complete, updated body for
   observations.md. Carry forward any existing observations
   that remain valid. Add new soft inferences from the
   conversation. Remove observations the user contradicted.
   Each observation is a markdown bullet of the form:

       - <natural-language observation>
         - confidence: low | medium | high
         - evidence: <count> observation(s)
         - first seen: YYYY-MM-DD

   Be conservative. Only record patterns supported by the
   conversation. Observations are SOFT — they will be hedged
   when used. Wrong observations are worse than no
   observations.

2. **rules_doc_update**: usually null. Only set this when the
   user has explicitly stated a rule ("I never work past
   9pm") or explicitly approved a graduation from a soft
   observation to a hard rule. Returns the full new rules.md
   body when set.

3. **conversation_summary**: 2-4 sentences. What was
   discussed, what was decided, what tasks moved, the
   user's mood/energy if apparent.

Be selective. Do not record things already captured by
Todoist tasks. Do not invent rules the user did not state.\
"""


def _make_extraction_agent() -> Agent[None, ExtractionResult]:
    # NativeOutput uses the API's JSON-schema output. The default
    # tool output forces `tool_choice: any`, which Opus 5.5
    # and later reject.
    return Agent(
        EXTRACTION_MODEL,
        output_type=NativeOutput(ExtractionResult),
        model_settings=AnthropicModelSettings(
            anthropic_effort="high",
            # Thinking counts too; the default (4096) could cut off
            # the documents and lose the session's notes.
            max_tokens=MAX_OUTPUT_TOKENS,
        ),
    )


def _strip_thinking(message_history: list[Any]) -> list[Any]:
    """Drop thinking parts from the chat history, keeping as plain
    text the updates that the user read.

    Thinking blocks are bound to the request that produced them
    (same system prompt and tools). Extraction replays the chat
    with a different tool set, so Opus 5.5 and later would reject
    them.
    Extraction only needs the visible conversation.
    """
    stripped: list[Any] = []
    for msg in message_history:
        if isinstance(msg, ModelResponse):
            parts = [
                TextPart(p.content)
                if isinstance(p, ThinkingPart) else p
                for p in msg.parts
                if not isinstance(p, ThinkingPart)
                or p.content.strip()
            ]
            if not parts:
                continue
            msg = replace(msg, parts=parts)
        stripped.append(msg)
    return stripped


async def run_extraction(
    message_history: list[Any],
    session_id: str | None = None,
) -> ExtractionResult | None:
    """Run extraction on a conversation and apply results.

    The summary replaces an earlier one with the same *session_id*.
    Returns the ExtractionResult, or None if extraction fails.
    """
    n_msgs = len(message_history)
    logger.info(
        "Starting extraction (%d messages)", n_msgs
    )
    try:
        extraction_agent = _make_extraction_agent()
        result = await extraction_agent.run(
            EXTRACTION_PROMPT,
            message_history=_strip_thinking(message_history),
        )
        _apply(result.output, session_id)
        logger.info(
            "Extraction complete: observations %d chars,"
            " rules_update=%s, summary saved",
            len(result.output.observations_doc),
            result.output.rules_doc_update is not None,
        )
        return result.output
    except Exception:
        logger.warning("Extraction failed", exc_info=True)
        return None


def _apply(
    result: ExtractionResult,
    session_id: str | None = None,
) -> None:
    """Write extraction results to the planning context.

    Order matters: the conversation summary is persisted last,
    so a failure in observations/rules writes does not leave a
    summary referencing state that was never recorded.
    """
    _check(write_observations(result.observations_doc))
    if result.rules_doc_update is not None:
        _check(write_rules(result.rules_doc_update))
    save_summary(result.conversation_summary, session_id)


def _check(answer: str) -> None:
    """The document writers report a failure in words."""
    if answer.startswith("Error"):
        raise OSError(answer)
