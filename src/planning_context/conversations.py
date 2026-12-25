"""Conversation history read/write operations."""

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NotRequired, TypedDict, cast

from .storage import commit_data, get_data_dir, read_json, write_json

logger = logging.getLogger("planning-context")


class ConversationEntry(TypedDict):
    """A single agent-conversation summary within a day's record.

    ``summary`` is the only field consumers in this codebase read.
    ``started_at`` is bookkeeping the writer always emits but no
    consumer touches — NotRequired so test fixtures and MCP-side
    callers can construct entries without filler timestamps.
    """

    summary: str
    started_at: NotRequired[str]
    session_id: NotRequired[str]


class Conversation(TypedDict):
    """A day's conversation file: date plus one or more summaries."""

    date: str
    entries: list[ConversationEntry]


def _conversations_dir() -> Path:
    return get_data_dir() / "conversations"


def _replace_summary(summary: str, session_id: str) -> str | None:
    """Replace the session's summary, if it has one. Returns the
    date it is filed under. Looks at the last two days' files, as
    dates are in UTC and a session can cross midnight there."""
    for path in sorted(
        _conversations_dir().glob("*.json"), reverse=True
    )[:2]:
        data = read_json(path)
        if not _is_valid_conversation(data):
            continue
        for entry in cast(Conversation, data)["entries"]:
            if entry.get("session_id") == session_id:
                entry["summary"] = summary
                write_json(path, data)
                return path.stem
    return None


def save_summary(summary: str, session_id: str | None = None) -> str:
    """Save a conversation summary for today. Appends if file already
    exists, or replaces the summary saved for the same *session_id*.

    Returns confirmation string.
    """
    if session_id and (day := _replace_summary(summary, session_id)):
        commit_data(
            _conversations_dir().parent,
            f"conversation: update summary for {day}",
        )
        return f"Conversation summary updated for {day}"

    now = datetime.now(timezone.utc)
    today_str = now.strftime("%Y-%m-%d")
    path = _conversations_dir() / f"{today_str}.json"

    entry: ConversationEntry = {
        "started_at": now.strftime("%Y-%m-%dT%H:%M:%S"),
        "summary": summary,
    }
    if session_id:
        entry["session_id"] = session_id

    data: Conversation
    if path.exists():
        existing = read_json(path)
        if isinstance(existing, dict) and "entries" in existing:
            data = cast(Conversation, existing)
            data["entries"].append(entry)
        else:
            logger.warning(
                "Unexpected format in %s — resetting to fresh entry", path.name
            )
            data = {"date": today_str, "entries": [entry]}
    else:
        data = {"date": today_str, "entries": [entry]}

    write_json(path, data)
    commit_data(path.parent.parent, f"conversation: save summary for {today_str}")
    logger.info(
        "Conversation summary saved for %s (%d chars)",
        today_str,
        len(summary),
    )
    return f"Conversation summary saved for {today_str}"


def _is_valid_conversation(data: object) -> bool:
    """Shape-check a parsed conversation file.

    The prompt renderer subscripts ``date``, ``entries``, and each
    entry's ``summary`` directly. Any file missing those will crash
    a downstream prompt build, so we filter at the read boundary
    rather than defending in every consumer.
    """
    if not isinstance(data, dict):
        return False
    d = cast(dict[str, Any], data)
    if "date" not in d or "entries" not in d:
        return False
    entries = d["entries"]
    if not isinstance(entries, list):
        return False
    for entry in cast(list[Any], entries):
        if not isinstance(entry, dict) or "summary" not in entry:
            return False
    return True


def list_summaries() -> list[Conversation]:
    """Return all conversation files, newest first.

    Files that fail shape validation are skipped and logged.
    """
    conv_dir = _conversations_dir()
    if not conv_dir.exists():
        return []

    files = sorted(conv_dir.glob("*.json"), reverse=True)
    results: list[Conversation] = []
    for f in files:
        data = read_json(f)
        if _is_valid_conversation(data):
            results.append(cast(Conversation, data))
        else:
            logger.warning(
                "Skipping malformed conversation file %s", f.name
            )
    return results


def delete_summary(date_str: str) -> bool:
    """Delete the conversation file for date_str
    (YYYY-MM-DD). Returns True if deleted, False if absent."""
    path = _conversations_dir() / f"{date_str}.json"
    if not path.exists():
        return False
    path.unlink()
    commit_data(
        path.parent.parent,
        f"conversation: delete summary for {date_str}",
    )
    logger.info(
        "Conversation summary deleted for %s", date_str
    )
    return True


def get_recent(count: int = 3) -> list[Conversation]:
    """Return the most recent `count` conversation files,
    newest first."""
    return list_summaries()[:count]
