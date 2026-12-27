"""Tests for the Nudge backend: REST client, snapshot, nightly
replan and the MCP task tools. All data is invented."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastmcp import FastMCP
from pydantic_ai import Agent
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from planning_agent.nudge_client import (
    INBOX_PROJECT_LINE,
    NudgeClient,
    NudgeError,
    NudgeItem,
)

CTX_HOME = "11111111-1111-1111-1111-111111111111"
CTX_ERRANDS = "22222222-2222-2222-2222-222222222222"
ID_A = "aaaaaaaa-0000-0000-0000-000000000001"
ID_B = "bbbbbbbb-0000-0000-0000-000000000002"


def _raw_item(
    item_id: str,
    title: str,
    due: str | None,
    *,
    time: str | None = None,
    priority: str = "none",
    lst: str = "nextAction",
    contexts: list[str] | None = None,
    repeat: bool = False,
    no_auto: bool = False,
    duration: int | None = None,
    deadline: str | None = None,
) -> dict[str, Any]:
    return {
        "id": item_id,
        "title": title,
        "notes": "",
        "list": lst,
        "priority": priority,
        "projectId": None,
        "contextIds": contexts or [],
        "deferUntil": None,
        "doNotAutoReschedule": no_auto,
        "duration": duration,
        "deadline": deadline,
        "due": {"date": due, "time": time} if due else None,
        "repeat": (
            {
                "rule": "FREQ=WEEKLY",
                "mode": "fixed",
                "start": due,
                "occurrence": due,
            }
            if repeat
            else None
        ),
        "reminders": [],
        "completedAt": None,
    }


class FakeNudge:
    """An in-memory stand-in for Nudge's REST API."""

    def __init__(self, items: list[dict[str, Any]]) -> None:
        self.items = items
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("Authorization") != "Bearer tok":
            return httpx.Response(401, json={"title": "Unauthorized"})
        path = request.url.path
        if request.method == "GET" and path == "/api/contexts":
            return httpx.Response(200, json=[
                {"id": CTX_HOME, "name": "home"},
                {"id": CTX_ERRANDS, "name": "Errands"},
            ])
        if request.method == "GET" and path == "/api/items":
            return httpx.Response(200, json=self.items)
        if request.method == "PUT" and path.endswith("/due"):
            item_id = path.split("/")[3]
            if item_id == "missing":
                return httpx.Response(
                    404, json={"detail": "No item missing."},
                )
            body = json.loads(request.content)
            return httpx.Response(200, json={
                "dryRun": False,
                "change": None,
                "data": {"id": item_id, "due": body},
            })
        return httpx.Response(404, json={"title": "Not found"})

    def client(self, token: str = "tok") -> NudgeClient:
        return NudgeClient(
            "https://nudge.example",
            token,
            transport=httpx.MockTransport(self.handler),
        )


# -- REST client --


class TestNudgeClient:
    def test_open_items_reads_fields_and_context_names(self) -> None:
        fake = FakeNudge([
            _raw_item(
                ID_A, "Buy stamps", "2026-03-02",
                time="09:30:00", priority="high",
                contexts=[CTX_ERRANDS, CTX_HOME], repeat=True,
                no_auto=True,
            ),
        ])
        with fake.client() as client:
            [item] = client.open_items()
        assert item.id == ID_A
        assert item.due_date == date(2026, 3, 2)
        assert item.due_time == "09:30:00"
        assert item.priority_label == "p1"
        assert item.is_recurring
        assert item.do_not_auto_reschedule
        assert set(item.context_names) == {"home", "Errands"}

    def test_line_matches_mcp_format(self) -> None:
        fake = FakeNudge([
            _raw_item(
                ID_A, "Buy stamps", "2026-03-02",
                time="09:30:00", priority="medium",
                contexts=[CTX_HOME, CTX_ERRANDS], repeat=True,
            ),
            _raw_item(ID_B, "Idea", None, lst="someday"),
        ])
        with fake.client() as client:
            a, b = client.open_items()
        assert a.line() == (
            f"[{ID_A}] Buy stamps | due: 2026-03-02 09:30"
            " (recurring) | p2 [Errands, home]"
        )
        assert b.line() == (
            f"[{ID_B}] Idea | due: no due date | p4"
            " | list: someday"
        )

    def test_duration_and_deadline_are_read_and_shown(self) -> None:
        fake = FakeNudge([
            _raw_item(
                ID_A, "Renew passport", "2026-03-02",
                duration=90, deadline="2026-04-15",
            ),
            _raw_item(ID_B, "Read a chapter", None, duration=5, lst="someday"),
        ])
        with fake.client() as client:
            a, b = client.open_items()
        assert a.duration_minutes == 90
        assert a.deadline == date(2026, 4, 15)
        assert a.line() == (
            f"[{ID_A}] Renew passport | due: 2026-03-02 | p4"
            " | duration: 1h 30m | deadline: 2026-04-15"
        )
        assert b.deadline is None
        assert b.line() == (
            f"[{ID_B}] Read a chapter | due: no due date | p4"
            " | list: someday | duration: 5m"
        )

    def test_reschedule_sends_date_time_and_idempotency_key(
        self,
    ) -> None:
        fake = FakeNudge([])
        with fake.client() as client:
            client.reschedule(ID_A, date(2026, 3, 5), "09:30:00")
            client.reschedule(ID_B, date(2026, 3, 6))
        first, second = fake.requests
        assert first.method == "PUT"
        assert first.url.path == f"/api/items/{ID_A}/due"
        assert json.loads(first.content) == {
            "date": "2026-03-05", "time": "09:30:00",
        }
        assert json.loads(second.content) == {"date": "2026-03-06"}
        keys = {
            r.headers["Idempotency-Key"] for r in fake.requests
        }
        assert len(keys) == 2

    def test_error_carries_problem_detail(self) -> None:
        fake = FakeNudge([])
        with fake.client() as client:
            with pytest.raises(NudgeError, match="No item missing"):
                client.reschedule("missing", date(2026, 3, 5))

    def test_bad_token_is_an_error(self) -> None:
        fake = FakeNudge([])
        with fake.client("wrong") as client:
            with pytest.raises(NudgeError, match="401"):
                client.open_items()

    def test_token_required(self) -> None:
        with pytest.raises(ValueError):
            NudgeClient("https://nudge.example", "")


# -- Snapshot --


class TestNudgeSnapshot:
    def test_overdue_and_upcoming(self) -> None:
        from planning_agent.context import (
            _fetch_nudge_snapshot,  # pyright: ignore[reportPrivateUsage]
        )

        today = date(2026, 3, 10)
        fake = FakeNudge([
            _raw_item(ID_A, "Late", "2026-03-08"),
            _raw_item(ID_B, "Soon", "2026-03-12"),
            _raw_item("c", "Far", "2026-04-30"),
            _raw_item("d", "Undated", None),
        ])
        with patch(
            "planning_agent.context.datetime"
        ) as mock_dt, fake.client() as client:
            mock_dt.now.return_value.date.return_value = today
            snapshot, n_overdue, n_upcoming = (
                _fetch_nudge_snapshot(client, days_ahead=14)
            )
        assert (n_overdue, n_upcoming) == (1, 1)
        assert "Overdue (1):" in snapshot
        assert f"[{ID_A}] Late" in snapshot
        assert "| p4 | overdue 2 days\n" in snapshot
        assert snapshot.count("| overdue ") == 1
        assert "Next 14 days (1):" in snapshot
        assert f"[{ID_B}] Soon" in snapshot
        assert "Far" not in snapshot
        assert "Undated" not in snapshot
        assert "Total: 1 overdue, 1 upcoming" in snapshot

    def test_error_is_reported_not_raised(self) -> None:
        from planning_agent.context import (
            _fetch_nudge_snapshot,  # pyright: ignore[reportPrivateUsage]
        )

        fake = FakeNudge([])
        with fake.client("wrong") as client:
            snapshot, n_overdue, n_upcoming = (
                _fetch_nudge_snapshot(client)
            )
        assert snapshot.startswith("Error loading tasks from Nudge")
        assert (n_overdue, n_upcoming) == (0, 0)

    def test_build_context_uses_nudge_when_token_set(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
    ) -> None:
        monkeypatch.setenv("PLANNING_AGENT_DATA_DIR", str(tmp_path))
        import planning_agent.context as context_mod

        monkeypatch.setattr(context_mod, "NUDGE_API_TOKEN", "tok")
        monkeypatch.setattr(
            context_mod, "TODOIST_API_KEY", "should-not-be-used",
        )
        monkeypatch.setattr(
            context_mod,
            "fetch_nudge_snapshot",
            lambda days_ahead=14: ("(nudge snapshot)", 2, 3),
        )
        monkeypatch.setattr(
            context_mod,
            "TodoistAPI",
            MagicMock(side_effect=AssertionError("Todoist used")),
        )
        monkeypatch.setattr(
            context_mod,
            "fetch_calendar_snapshot",
            lambda *_a, **_k: "(stub calendar)",
        )

        ctx = context_mod.build_context(lazy=False)
        assert ctx.todoist_snapshot == "(nudge snapshot)"
        assert ctx.inbox_project == INBOX_PROJECT_LINE
        assert (ctx.n_overdue, ctx.n_upcoming) == (2, 3)

        lazy = context_mod.build_context(lazy=True)
        assert lazy.todoist_snapshot == (
            context_mod.LAZY_TODOIST_PLACEHOLDER
        )
        assert (lazy.n_overdue, lazy.n_upcoming) == (2, 3)

    def test_today_context_uses_nudge_when_token_set(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
    ) -> None:
        monkeypatch.setenv("PLANNING_AGENT_DATA_DIR", str(tmp_path))
        import planning_agent.replan_today as replan_mod

        seen: list[int] = []

        def fake_snapshot(days_ahead: int = 14) -> tuple[str, int, int]:
            seen.append(days_ahead)
            return ("(today)", 1, 4)

        monkeypatch.setattr(replan_mod, "NUDGE_API_TOKEN", "tok")
        monkeypatch.setattr(
            replan_mod, "fetch_nudge_snapshot", fake_snapshot,
        )
        monkeypatch.setattr(
            replan_mod,
            "fetch_calendar_snapshot",
            lambda *_a, **_k: "(stub calendar)",
        )
        ctx = replan_mod.build_today_context()
        assert seen == [0]
        assert ctx.todoist_snapshot == "(today)"
        assert ctx.inbox_project == INBOX_PROJECT_LINE


# -- Nightly --


def _item(
    item_id: str,
    due: date | None,
    **kwargs: Any,
) -> NudgeItem:
    fields: dict[str, Any] = {
        "id": item_id,
        "title": f"task {item_id}",
        "list": "nextAction",
        "priority": "none",
        "context_names": (),
        "due_date": due,
        "due_time": None,
        "is_recurring": False,
        "do_not_auto_reschedule": False,
    }
    fields.update(kwargs)
    return NudgeItem(**fields)


class TestNightlyNudge:
    def test_select_overdue_filters(self) -> None:
        from planning_agent.main_nightly import select_nudge_overdue

        today = date(2026, 3, 10)
        items = [
            _item("late", today - timedelta(days=2)),
            _item("today", today),
            _item("future", today + timedelta(days=1)),
            _item("undated", None),
            _item("p1", today - timedelta(days=1), priority="high"),
            _item(
                "flag", today - timedelta(days=1),
                do_not_auto_reschedule=True,
            ),
            _item(
                "label", today - timedelta(days=1),
                context_names=("No_Reschedule",),
            ),
            _item(
                "medium", today - timedelta(days=1),
                priority="medium",
            ),
        ]
        selected = select_nudge_overdue(items, today, "no_reschedule")
        assert [i.id for i in selected] == ["late", "medium"]

    def test_plan_uses_default_hours_and_no_deadline(self) -> None:
        from planning_agent.main_nightly import plan_nightly_nudge

        today = date(2026, 3, 10)
        overdue = [
            _item(str(n), today - timedelta(days=1)) for n in range(3)
        ]
        placed = plan_nightly_nudge(
            overdue, today=today,
            capacity_hours=50.0, default_task_hours=1.0,
        )
        assert [i.id for i, _ in placed] == ["0", "1", "2"]
        assert all(day >= today for _, day in placed)

    def test_plan_uses_duration_and_deadline(self) -> None:
        from planning_agent.main_nightly import plan_nightly_nudge

        today = date(2026, 3, 10)
        deadline = today + timedelta(days=2)
        late = today - timedelta(days=1)

        def place(items: list[NudgeItem]) -> dict[str, date]:
            return {
                i.id: day for i, day in plan_nightly_nudge(
                    items, today=today,
                    capacity_hours=10.0, default_task_hours=1.0,
                )
            }

        # Two 1-hour tasks share a week; two 6-hour ones cannot.
        short = place([_item("a", late), _item("b", late)])
        long = place([
            _item("a", late, duration_minutes=360),
            _item("b", late, duration_minutes=360),
        ])
        assert abs((short["b"] - short["a"]).days) < 7
        assert abs((long["b"] - long["a"]).days) >= 1
        assert max(long.values()) > max(short.values())

        placed = place([_item("due", late, deadline=deadline)])
        assert today <= placed["due"] <= deadline

    def test_missed_deadline_is_logged_and_placed_today(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from planning_agent.main_nightly import plan_nightly_nudge

        today = date(2026, 3, 10)
        item = _item(
            "late", today - timedelta(days=2),
            deadline=today - timedelta(days=1),
        )
        with caplog.at_level(logging.WARNING):
            placed = plan_nightly_nudge(
                [item], today=today,
                capacity_hours=10.0, default_task_hours=1.0,
            )
        assert placed == [(item, today)]
        assert "Deadline missed for late" in caplog.text

    def _config(self) -> MagicMock:
        cfg = MagicMock()
        cfg.NUDGE_API_TOKEN = "tok"
        cfg.NUDGE_URL = "https://nudge.example"
        cfg.TODOIST_API_KEY = ""
        cfg.USER_TZ = "America/New_York"
        cfg.NIGHTLY_DEFAULT_CAPACITY_HOURS = 50.0
        cfg.NIGHTLY_DEFAULT_TASK_HOURS = 1.0
        return cfg

    def _run(
        self,
        fake: FakeNudge,
        dry_run: bool,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> list[tuple[str, str, date]]:
        monkeypatch.setenv("PLANNING_AGENT_DATA_DIR", str(tmp_path))
        import planning_agent.main_nightly as nightly

        monkeypatch.setattr(nightly, "config", self._config())
        monkeypatch.setattr(
            nightly,
            "NudgeClient",
            lambda url, token: fake.client(token),
        )
        monkeypatch.setattr(
            nightly,
            "TodoistAPI",
            MagicMock(side_effect=AssertionError("Todoist used")),
        )
        return asyncio.run(nightly.run_nightly(dry_run=dry_run))

    def test_reschedules_overdue_keeping_time(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake = FakeNudge([
            _raw_item(ID_A, "Late", "2020-01-01", time="07:15:00"),
            _raw_item(ID_B, "Pinned", "2020-01-01", priority="high"),
        ])
        moves = self._run(fake, False, tmp_path, monkeypatch)
        assert [m[0] for m in moves] == [ID_A]
        puts = [r for r in fake.requests if r.method == "PUT"]
        assert len(puts) == 1
        assert puts[0].url.path == f"/api/items/{ID_A}/due"
        body = json.loads(puts[0].content)
        assert body["time"] == "07:15:00"
        assert date.fromisoformat(body["date"]) == moves[0][2]

        from planning_context import deferrals

        assert ID_A in deferrals.all_counts()

    def test_dry_run_writes_nothing(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake = FakeNudge([_raw_item(ID_A, "Late", "2020-01-01")])
        moves = self._run(fake, True, tmp_path, monkeypatch)
        assert [m[0] for m in moves] == [ID_A]
        assert not [r for r in fake.requests if r.method == "PUT"]

        from planning_context import deferrals

        assert deferrals.all_counts() == {}

    def test_one_failure_does_not_stop_the_night(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake = FakeNudge([
            _raw_item("missing", "Gone", "2020-01-01"),
            _raw_item(ID_A, "Late", "2020-01-02"),
        ])
        moves = self._run(fake, False, tmp_path, monkeypatch)
        assert [m[0] for m in moves] == [ID_A]


# -- MCP task tools --


def _fake_nudge_mcp() -> tuple[FastMCP, list[tuple[str, Any]]]:
    """A stand-in for Nudge's MCP server with a few of its tools."""
    server = FastMCP("fake-nudge")
    calls: list[tuple[str, Any]] = []

    @server.tool
    def get_task(task_id: str) -> str:  # pyright: ignore[reportUnusedFunction]
        calls.append(("get_task", task_id))
        return f"[{task_id}] Buy stamps | post office | due: no due date | p4"

    @server.tool
    def complete_task(task_id: str) -> str:  # pyright: ignore[reportUnusedFunction]
        calls.append(("complete_task", task_id))
        return f"Completed task {task_id}."

    @server.tool
    def update_task(task_id: str, project_id: str | None = None) -> str:  # pyright: ignore[reportUnusedFunction]
        calls.append(("update_task", (task_id, project_id)))
        return f"Updated task {task_id}."

    @server.tool
    def reschedule_tasks(tasks: list[dict[str, str]]) -> str:  # pyright: ignore[reportUnusedFunction]
        calls.append(("reschedule_tasks", tasks))
        return f"Rescheduled {len(tasks)} task(s)."

    @server.tool
    def delete_task(task_id: str) -> str:  # pyright: ignore[reportUnusedFunction]
        calls.append(("delete_task", task_id))
        raise ValueError(f"Error: The task {task_id} is completed.")

    return server, calls


def _model_calling(
    tool: str,
    args: dict[str, Any],
    says: str = "Here is what I suggest.",
) -> FunctionModel:
    """A model that says *says* and calls *tool* once, then echoes
    its result."""

    def respond(
        messages: list[ModelMessage], info: AgentInfo,
    ) -> ModelResponse:
        del info
        for message in messages:
            for part in message.parts:
                if isinstance(part, ToolReturnPart):
                    return ModelResponse(
                        parts=[TextPart(str(part.content))]
                    )
                if part.part_kind == "retry-prompt":
                    return ModelResponse(
                        parts=[TextPart(str(part.content))]
                    )
        return ModelResponse(
            parts=[
                *([TextPart(says)] if says else []),
                ToolCallPart(tool_name=tool, args=args),
            ]
        )

    return FunctionModel(respond)


async def _run_with_toolset(
    tool: str,
    args: dict[str, Any],
    confirm_answer: bool,
    says: str = "Here is what I suggest.",
) -> tuple[str, list[tuple[str, Any]], list[tuple[str, str]], list[str]]:
    from planning_agent.nudge_tools import build_nudge_toolset

    server, calls = _fake_nudge_mcp()
    prompts: list[tuple[str, str]] = []
    events: list[str] = []

    async def confirm(name: str, detail: str) -> bool:
        prompts.append((name, detail))
        return confirm_answer

    async def debug(kind: str, data: dict[str, Any]) -> None:
        del data
        events.append(kind)

    toolset = build_nudge_toolset(
        confirm, debug, client=server, token=None,
    )
    agent: Agent[None, str] = Agent(
        _model_calling(tool, args, says), toolsets=[toolset],
    )
    result = await agent.run("go")
    return result.output, calls, prompts, events


class TestNudgeTools:
    @pytest.mark.anyio
    async def test_write_asks_first_and_runs_when_confirmed(
        self,
    ) -> None:
        output, calls, prompts, events = await _run_with_toolset(
            "complete_task", {"task_id": ID_A}, True,
        )
        # The prompt names the task by its title, read first.
        assert prompts == [("complete_task", 'Complete "Buy stamps | post office"')]
        assert calls == [("get_task", ID_A), ("complete_task", ID_A)]
        assert output == f"Completed task {ID_A}."
        assert events == ["tool_call", "tool_result"]

    @pytest.mark.anyio
    async def test_write_declined_never_reaches_nudge(self) -> None:
        output, calls, prompts, _ = await _run_with_toolset(
            "complete_task", {"task_id": ID_A}, False,
        )
        assert prompts == [("complete_task", 'Complete "Buy stamps | post office"')]
        assert calls == [("get_task", ID_A)]
        assert output == "Cancelled by user."

    @pytest.mark.anyio
    async def test_read_does_not_ask(self) -> None:
        output, calls, prompts, _ = await _run_with_toolset(
            "get_task", {"task_id": ID_A}, False,
        )
        assert prompts == []
        assert calls == [("get_task", ID_A)]
        assert "Buy stamps | post office" in output

    @pytest.mark.anyio
    async def test_refusal_reaches_the_model(self) -> None:
        output, calls, _, events = await _run_with_toolset(
            "delete_task", {"task_id": ID_A}, True,
        )
        assert calls == [("get_task", ID_A), ("delete_task", ID_A)]
        assert "is completed" in output
        assert "exception" in events

    @pytest.mark.anyio
    async def test_reschedule_prompt_lists_titles_and_dates(
        self,
    ) -> None:
        output, calls, prompts, _ = await _run_with_toolset(
            "reschedule_tasks",
            {"tasks": [
                {"task_id": ID_A, "date": "2026-12-14"},
                {"task_id": ID_B, "date": "2026-12-15", "time": "09:30"},
            ]},
            True,
        )
        assert prompts == [(
            "reschedule_tasks",
            "Move 2 tasks:\nBuy stamps | post office → 2026-12-14"
            "\nBuy stamps | post office → 2026-12-15 09:30",
        )]
        assert calls[-1][0] == "reschedule_tasks"
        assert output == "Rescheduled 2 task(s)."

    @pytest.mark.anyio
    async def test_update_prompt_shows_the_new_values(self) -> None:
        _, _, prompts, _ = await _run_with_toolset(
            "update_task",
            {"task_id": ID_A, "project_id": "proj-9"},
            False,
        )
        assert prompts == [(
            "update_task",
            'Change "Buy stamps | post office": project_id = proj-9',
        )]

    @pytest.mark.anyio
    @pytest.mark.parametrize("args", [{}, {"tasks": []}])
    async def test_reschedule_with_no_tasks_is_refused_unasked(
        self, args: dict[str, Any],
    ) -> None:
        from planning_agent.reschedule_guard import NO_TASKS

        output, calls, prompts, _ = await _run_with_toolset(
            "reschedule_tasks", args, True,
        )
        assert prompts == []
        assert calls == []
        assert output == NO_TASKS

    @pytest.mark.anyio
    async def test_a_whole_backlog_in_one_call_is_refused_unasked(
        self,
    ) -> None:
        from planning_agent.reschedule_guard import too_many

        tasks = [
            {"task_id": f"invented-{n}", "date": "2026-12-28"}
            for n in range(30)
        ]
        output, calls, prompts, _ = await _run_with_toolset(
            "reschedule_tasks", {"tasks": tasks}, True,
        )
        assert (output, calls, prompts) == (too_many(30), [], [])

        output, calls, prompts, _ = await _run_with_toolset(
            "reschedule_tasks", {"tasks": tasks[:8]}, True,
        )
        assert output == "Rescheduled 8 task(s)."
        # Every task by title, none by its id.
        assert "invented-" not in prompts[0][1]

    @pytest.mark.anyio
    async def test_reschedule_before_any_words_is_refused_unasked(
        self,
    ) -> None:
        from planning_agent.reschedule_guard import EXPLAIN_FIRST

        output, calls, prompts, _ = await _run_with_toolset(
            "reschedule_tasks",
            {"tasks": [{"task_id": ID_A, "date": "2026-12-28"}]},
            True,
            says="",
        )
        assert (output, calls, prompts) == (EXPLAIN_FIRST, [], [])

    @pytest.mark.anyio
    async def test_reschedule_prompt_flags_no_auto_reschedule(
        self,
    ) -> None:
        from planning_agent.nudge_tools import describe_for_confirm

        async def call_tool(
            name: str,
            args: dict[str, Any],
            *,
            metadata: dict[str, Any] | None = None,
        ) -> str:
            del name, metadata
            mark = (
                " | no auto-reschedule"
                if args["task_id"] == ID_A else ""
            )
            return (
                f"[{args['task_id']}] Water plants"
                f" | due: 2026-06-01 | p4{mark}\n"
                "  Description: not no auto-reschedule"
            )

        detail = await describe_for_confirm(
            call_tool,
            "reschedule_tasks",
            {"tasks": [
                {"task_id": ID_A, "date": "2026-12-28"},
                {"task_id": ID_B, "date": "2026-12-28"},
            ]},
        )
        assert detail == (
            "Move 2 tasks:\n"
            "Water plants (marked no auto-reschedule) → 2026-12-28\n"
            "Water plants → 2026-12-28"
        )

    def test_describe_call_matches_todoist_details(self) -> None:
        from planning_agent.nudge_tools import describe_call

        assert describe_call(
            "update_task", {"task_id": "x", "project_id": "inbox"},
        ) == "x -> project inbox"
        assert describe_call(
            "add_task", {"content": "Call", "due_string": "tomorrow"},
        ) == '"Call" due=tomorrow'
        assert describe_call(
            "find_tasks_by_date",
            {"start_date": "2026-03-01", "end_date": "2026-03-07"},
        ) == "2026-03-01 to 2026-03-07"

    @pytest.mark.anyio
    async def test_unknown_tool_asks_first(self) -> None:
        from planning_agent.nudge_tools import make_process_tool_call

        prompts: list[str] = []

        async def confirm(name: str, detail: str) -> bool:
            del detail
            prompts.append(name)
            return False

        async def call_tool(
            name: str,
            args: dict[str, Any],
            *,
            metadata: dict[str, Any] | None = None,
        ) -> str:
            raise AssertionError("should not be called")

        process = make_process_tool_call(confirm, None)
        result = await process(
            MagicMock(), call_tool, "archive_everything", {},
        )
        assert result == "Cancelled by user."
        assert prompts == ["archive_everything"]


class TestRegisterTaskTools:
    def _agent(self) -> Agent[Any, str]:
        from planning_agent.context import PlanningContext

        return Agent("test", deps_type=PlanningContext, output_type=str)

    async def _noop(self, name: str, detail: str = "") -> bool:
        return True

    def test_nudge_when_token_set(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import planning_agent.agent as agent_mod

        monkeypatch.setattr(agent_mod, "NUDGE_API_TOKEN", "tok")
        agent = self._agent()
        agent_mod.register_task_tools(agent, self._noop, None)
        names = set(
            agent._function_toolset.tools  # pyright: ignore[reportPrivateUsage]
        )
        assert "complete_task" not in names
        assert [
            t.id for t in agent.toolsets if t.id == "nudge"
        ] == ["nudge"]

    def test_todoist_when_token_unset(self) -> None:
        import planning_agent.agent as agent_mod

        agent = self._agent()
        agent_mod.register_task_tools(agent, self._noop, None)
        names = set(
            agent._function_toolset.tools  # pyright: ignore[reportPrivateUsage]
        )
        assert "complete_task" in names
        assert not [t for t in agent.toolsets if t.id == "nudge"]


def test_toolset_builds_from_a_url() -> None:
    # Production passes a URL, not an in-process server. With a
    # fastmcp older than pydantic-ai's fastmcp-slim installed over
    # it, building the HTTP transport raised TypeError ('verify').
    from planning_agent.nudge_tools import build_nudge_toolset, mcp_url

    async def confirm(name: str, detail: str) -> bool:
        return True

    toolset = build_nudge_toolset(
        confirm,
        None,
        client=mcp_url("https://nudge.example"),
        token="tok",
    )
    assert toolset.client is not None
