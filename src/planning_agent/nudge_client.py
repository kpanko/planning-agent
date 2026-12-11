"""A small client for Nudge's REST API.

Used where planning-agent needs structured task data rather than
the MCP tools' text: the context snapshot and the nightly replan.
The chat tools go through Nudge's MCP server instead (see
``nudge_tools``).

Nudge's API: every request carries ``Authorization: Bearer
<token>``; every write may carry an ``Idempotency-Key`` so that a
retried request is not applied twice.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any, cast

import httpx

# Nudge's priorities, as Todoist's p1 (highest) to p4 (none).
_PRIORITY_LABEL = {
    "high": "p1",
    "medium": "p2",
    "low": "p3",
    "none": "p4",
}

# Lists other than Next actions, named as Nudge's MCP tools name
# them in a task line.
_LIST_LABEL = {
    "inbox": "inbox",
    "waitingFor": "waiting for",
    "someday": "someday",
}

INBOX_PROJECT_LINE = "Inbox project: Inbox (ID: inbox)"


class NudgeError(RuntimeError):
    """A request to Nudge failed."""


@dataclass(frozen=True)
class NudgeItem:
    """The fields of a Nudge item that planning-agent reads."""

    id: str
    title: str
    list: str
    priority: str
    context_names: tuple[str, ...]
    due_date: date | None
    # "HH:MM:SS" as Nudge sends it, or None for any time that day.
    due_time: str | None
    is_recurring: bool
    do_not_auto_reschedule: bool
    # Whole minutes, or None if Nudge has no duration for it.
    duration_minutes: int | None = None
    # The day it must be done by, apart from the due date.
    deadline: date | None = None

    @property
    def priority_label(self) -> str:
        return _PRIORITY_LABEL.get(self.priority, "p4")

    def line(self) -> str:
        """One line in the format of Nudge's MCP tools (and of
        planning-agent's former Todoist snapshot)."""
        if self.due_date is None:
            due = "no due date"
        else:
            due = self.due_date.isoformat()
            if self.due_time:
                due += " " + self.due_time[:5]
        recurring = " (recurring)" if self.is_recurring else ""
        contexts = (
            " [" + ", ".join(
                sorted(self.context_names, key=str.lower)
            ) + "]"
            if self.context_names
            else ""
        )
        text = (
            f"[{self.id}] {self.title}"
            f" | due: {due}{recurring}"
            f" | {self.priority_label}{contexts}"
        )
        if self.list in _LIST_LABEL:
            text += f" | list: {_LIST_LABEL[self.list]}"
        if self.duration_minutes is not None:
            text += f" | duration: {_duration(self.duration_minutes)}"
        if self.deadline is not None:
            text += f" | deadline: {self.deadline.isoformat()}"
        if self.do_not_auto_reschedule:
            text += " | no auto-reschedule"
        return text


class NudgeClient:
    """Synchronous client for the parts of Nudge's REST API that
    planning-agent uses."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 30.0,
    ) -> None:
        if not token:
            raise ValueError("A Nudge API token is required.")
        self._http = httpx.Client(
            base_url=base_url.rstrip("/") + "/api",
            headers={"Authorization": f"Bearer {token}"},
            transport=transport,
            timeout=timeout,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> NudgeClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _request(
        self,
        method: str,
        path: str,
        **kwargs: Any,
    ) -> Any:
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise NudgeError(
                f"{method} {path} failed: {exc}"
            ) from exc
        if response.is_error:
            raise NudgeError(
                f"{method} {path} answered"
                f" {response.status_code}: {_problem(response)}"
            )
        return response.json()

    def context_names(self) -> dict[str, str]:
        """Context names by id."""
        contexts = cast(
            list[dict[str, Any]], self._request("GET", "/contexts")
        )
        return {str(c["id"]): str(c["name"]) for c in contexts}

    def open_items(self) -> list[NudgeItem]:
        """Every open item, with its contexts' names."""
        names = self.context_names()
        raw = cast(
            list[dict[str, Any]], self._request("GET", "/items")
        )
        return [_item(r, names) for r in raw]

    def reschedule(
        self,
        item_id: str,
        day: date,
        time: str | None = None,
    ) -> None:
        """Move an item's due date, keeping its repeat rule.

        *time* is the time of day to keep (``HH:MM`` or
        ``HH:MM:SS``); None leaves the item due any time that day.
        """
        body: dict[str, Any] = {"date": day.isoformat()}
        if time:
            body["time"] = time
        self._request(
            "PUT",
            f"/items/{item_id}/due",
            json=body,
            headers={"Idempotency-Key": f"planning-agent-{uuid.uuid4()}"},
        )


def _duration(minutes: int) -> str:
    """As Nudge's MCP tools write it: 45m, 2h, 1h 30m."""
    hours, rest = divmod(minutes, 60)
    if hours == 0:
        return f"{rest}m"
    if rest == 0:
        return f"{hours}h"
    return f"{hours}h {rest}m"


def _item(raw: dict[str, Any], names: dict[str, str]) -> NudgeItem:
    due = cast(dict[str, Any] | None, raw.get("due"))
    duration = raw.get("duration")
    deadline = raw.get("deadline")
    context_ids = cast(list[Any], raw.get("contextIds") or [])
    return NudgeItem(
        id=str(raw["id"]),
        title=str(raw.get("title", "")),
        list=str(raw.get("list", "")),
        priority=str(raw.get("priority", "none")),
        context_names=tuple(
            names.get(str(cid), str(cid)) for cid in context_ids
        ),
        due_date=(
            date.fromisoformat(str(due["date"])) if due else None
        ),
        due_time=(
            str(due["time"]) if due and due.get("time") else None
        ),
        is_recurring=raw.get("repeat") is not None,
        do_not_auto_reschedule=bool(
            raw.get("doNotAutoReschedule", False)
        ),
        duration_minutes=(
            int(duration) if duration is not None else None
        ),
        deadline=(
            date.fromisoformat(str(deadline)) if deadline else None
        ),
    )


def _problem(response: httpx.Response) -> str:
    """The detail of a problem response, or its text."""
    try:
        body = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(body, dict):
        problem = cast(dict[str, Any], body)
        for key in ("detail", "title"):
            if problem.get(key):
                return str(problem[key])
    return response.text[:200]
