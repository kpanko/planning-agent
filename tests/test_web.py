"""Integration tests for the FastAPI web interface."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import (
    AsyncMock,
    MagicMock,
    PropertyMock,
    patch,
)
from urllib.parse import parse_qs, urlsplit

import pytest
from itsdangerous import URLSafeTimedSerializer
from pydantic_ai.messages import PartDeltaEvent, TextPartDelta
from starlette.testclient import TestClient

from planning_agent import auth, chat_session
from planning_agent.context import (
    CALENDAR_NEEDS_RECONNECT,
    CALENDAR_NOT_CONNECTED,
)
from planning_agent.main_web import app

_TEST_SECRET = "test-secret-for-tests"
_TEST_EMAIL = "test@example.com"


@pytest.fixture(autouse=True)
def _own_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """No chat session is left from another test, or in the
    developer's own data directory."""
    monkeypatch.setenv("PLANNING_AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(chat_session, "_sessions", {})


def _session_cookies() -> dict[str, str]:
    """Return a valid signed session cookie for tests."""
    signer = URLSafeTimedSerializer(_TEST_SECRET)
    return {"pa_session": signer.dumps(_TEST_EMAIL)}


def _make_mock_agent(reply: str = "Hello from agent"):
    """Return a mock agent that streams reply via event_stream_handler."""
    mock_result = MagicMock()
    mock_result.all_messages.return_value = []

    async def _run_impl(
        msg: str,
        *,
        deps: Any,
        message_history: Any,
        event_stream_handler: Any = None,
        **kwargs: Any,
    ) -> Any:
        if event_stream_handler is not None:
            async def _events() -> AsyncIterator[Any]:
                yield PartDeltaEvent(
                    index=0,
                    delta=TextPartDelta(content_delta=reply),
                )
            await event_stream_handler(None, _events())
        return mock_result

    mock_agent = MagicMock()
    mock_agent.run = AsyncMock(side_effect=_run_impl)
    return mock_agent


def _make_mock_context():
    return MagicMock()


# ── Internal nightly replan endpoint ──────────────────────


class TestInternalNightlyReplan:
    _PATH = "/internal/nightly-replan"
    _TOKEN = "test-nightly-token"

    def test_disabled_when_token_unset(self):
        with patch(
            "planning_agent.main_web.config.NIGHTLY_REPLAN_TOKEN",
            "",
        ):
            with TestClient(app) as c:
                r = c.post(self._PATH)
        assert r.status_code == 503

    def test_missing_auth_header_rejected(self):
        with patch(
            "planning_agent.main_web.config.NIGHTLY_REPLAN_TOKEN",
            self._TOKEN,
        ):
            with TestClient(app) as c:
                r = c.post(self._PATH)
        assert r.status_code == 401

    def test_wrong_token_rejected(self):
        with patch(
            "planning_agent.main_web.config.NIGHTLY_REPLAN_TOKEN",
            self._TOKEN,
        ):
            with TestClient(app) as c:
                r = c.post(
                    self._PATH,
                    headers={"Authorization": "Bearer nope"},
                )
        assert r.status_code == 401

    def test_wrong_scheme_rejected(self):
        with patch(
            "planning_agent.main_web.config.NIGHTLY_REPLAN_TOKEN",
            self._TOKEN,
        ):
            with TestClient(app) as c:
                r = c.post(
                    self._PATH,
                    headers={
                        "Authorization": f"Basic {self._TOKEN}",
                    },
                )
        assert r.status_code == 401

    def test_valid_token_runs_nightly(self):
        from datetime import date

        async def _fake_run(dry_run: bool = False):
            return [("tid1", "task one", date(2026, 4, 8))]

        with (
            patch(
                "planning_agent.main_web.config.NIGHTLY_REPLAN_TOKEN",
                self._TOKEN,
            ),
            patch(
                "planning_agent.main_web.run_nightly",
                side_effect=_fake_run,
            ) as mock_run,
        ):
            with TestClient(app) as c:
                r = c.post(
                    self._PATH + "?dry_run=true",
                    headers={
                        "Authorization": f"Bearer {self._TOKEN}",
                    },
                )

        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["dry_run"] is True
        assert body["moved"] == 1
        assert body["moves"][0]["task_id"] == "tid1"
        assert body["moves"][0]["target_day"] == "2026-04-08"
        mock_run.assert_called_once_with(dry_run=True)

    def test_run_failure_returns_500(self):
        async def _boom(dry_run: bool = False):
            raise RuntimeError("todoist down")

        with (
            patch(
                "planning_agent.main_web.config.NIGHTLY_REPLAN_TOKEN",
                self._TOKEN,
            ),
            patch(
                "planning_agent.main_web.run_nightly",
                side_effect=_boom,
            ),
        ):
            with TestClient(app) as c:
                r = c.post(
                    self._PATH,
                    headers={
                        "Authorization": f"Bearer {self._TOKEN}",
                    },
                )
        assert r.status_code == 500
        assert "todoist down" in r.json()["error"]


# ── HTTP routes ────────────────────────────────────────────


class TestLoginRoute:
    def test_unauthenticated_get_index_redirects(self):
        with TestClient(app, follow_redirects=False) as c:
            response = c.get("/")
        assert response.status_code == 303
        assert response.headers["location"] == "/login"

    def test_login_page_returns_200(self):
        with TestClient(app) as c:
            response = c.get("/login")
        assert response.status_code == 200
        assert "text/html" in response.headers[
            "content-type"
        ]


def _google(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query)


class TestGoogleSignIn:
    """Sign-in asks for the address; the calendar is asked apart."""

    @pytest.fixture(autouse=True)
    def _secret(self) -> Any:
        with (
            patch("planning_agent.auth.WEB_SECRET", _TEST_SECRET),
            patch("planning_agent.auth.GOOGLE_CLIENT_ID", "id"),
            patch(
                "planning_agent.auth.BASE_URL",
                "https://testserver",
            ),
            patch(
                "planning_agent.auth.ALLOWED_GOOGLE_EMAIL",
                _TEST_EMAIL,
            ),
        ):
            yield

    def _client(self, signed_in: bool = False) -> TestClient:
        return TestClient(
            app,
            base_url="https://testserver",
            follow_redirects=False,
            cookies=_session_cookies() if signed_in else None,
        )

    def test_sign_in_asks_for_no_sensitive_scope(self):
        with self._client() as c:
            response = c.get("/login/google")
        query = _google(response.headers["location"])
        assert query["scope"] == [
            "openid"
            " https://www.googleapis.com/auth/userinfo.email"
        ]
        # Would bring the calendar scope back in.
        assert "include_granted_scopes" not in query
        assert "prompt" not in query

    def test_calendar_connect_asks_for_the_calendar(self):
        with self._client(signed_in=True) as c:
            response = c.get("/calendar/connect")
        query = _google(response.headers["location"])
        assert "calendar.readonly" in query["scope"][0]
        assert query["access_type"] == ["offline"]
        assert query["prompt"] == ["consent"]

    def test_calendar_connect_requires_sign_in(self):
        with self._client() as c:
            response = c.get("/calendar/connect")
        assert response.headers["location"] == "/login"

    @pytest.mark.parametrize(
        ("start", "saves"),
        [("/login/google", 0), ("/calendar/connect", 1)],
    )
    def test_only_the_calendar_answer_is_saved(
        self, start: str, saves: int
    ):
        with (
            self._client(signed_in=True) as c,
            patch(
                "planning_agent.auth._flow",
                wraps=auth._flow,
            ) as flow,
            patch(
                "google_auth_oauthlib.flow.Flow.fetch_token"
            ),
            patch(
                "google_auth_oauthlib.flow.Flow.credentials",
                new_callable=PropertyMock,
            ),
            patch(
                "planning_agent.main_web.verify_email",
                return_value=_TEST_EMAIL,
            ),
            patch(
                "planning_agent.main_web.save_credentials"
            ) as save,
        ):
            asked = c.get(start).headers["location"]
            state = _google(asked)["state"][0]
            response = c.get(
                "/oauth/callback",
                params={"code": "x", "state": state},
            )
        assert response.headers["location"] == "/"
        assert save.call_count == saves
        # The code is exchanged for the scopes that were asked for.
        assert flow.call_args_list[0].args == (
            flow.call_args_list[1].args
        )


class TestIndexRoute:
    def test_returns_200_with_session(self):
        with patch(
            "planning_agent.auth.WEB_SECRET", _TEST_SECRET
        ):
            client = TestClient(app)
            client.cookies.update(_session_cookies())
            response = client.get("/")
        assert response.status_code == 200

    def test_returns_html_with_session(self):
        with patch(
            "planning_agent.auth.WEB_SECRET", _TEST_SECRET
        ):
            client = TestClient(app)
            client.cookies.update(_session_cookies())
            response = client.get("/")
        assert "text/html" in response.headers[
            "content-type"
        ]

    def test_contains_websocket_script(self):
        with patch(
            "planning_agent.auth.WEB_SECRET", _TEST_SECRET
        ):
            client = TestClient(app)
            client.cookies.update(_session_cookies())
            response = client.get("/")
        assert "WebSocket" in response.text

    def test_index_page_labels_sunday_review(self):
        with patch(
            "planning_agent.auth.WEB_SECRET", _TEST_SECRET
        ):
            client = TestClient(app)
            client.cookies.update(_session_cookies())
            response = client.get("/")
        body = response.text.lower()
        assert "sunday" in body and "review" in body

    def test_index_links_to_today(self):
        with patch(
            "planning_agent.auth.WEB_SECRET", _TEST_SECRET
        ):
            client = TestClient(app)
            client.cookies.update(_session_cookies())
            response = client.get("/")
        assert response.status_code == 200
        assert 'href="/today"' in response.text


class TestTodayRoute:
    def test_today_page_requires_auth(self):
        with TestClient(app, follow_redirects=False) as c:
            resp = c.get("/today")
        assert resp.status_code in (303, 401)

    def test_today_page_with_auth_renders(self):
        with patch(
            "planning_agent.auth.WEB_SECRET", _TEST_SECRET
        ):
            client = TestClient(app)
            client.cookies.update(_session_cookies())
            resp = client.get("/today")
        assert resp.status_code == 200
        body = resp.text.lower()
        assert "replan today" in body


class TestWebSocketToday:
    def test_ws_today_uses_today_context_and_agent(self):
        import inspect

        import planning_agent.main_web as web

        src = inspect.getsource(web.websocket_today_endpoint)
        assert "build_today_context" in src
        assert "create_today_agent" in src
        assert "run_extraction_on_close=False" in src

    def test_ws_today_does_not_fire_extraction(self):
        """A /ws/today session must NOT call run_extraction."""
        mock_agent = _make_mock_agent("ok")
        extraction_calls: list[Any] = []

        async def _fake_extraction(history: Any) -> None:
            extraction_calls.append(history)

        with (
            patch(
                "planning_agent.auth.WEB_SECRET",
                _TEST_SECRET,
            ),
            patch("planning_agent.main_web.DEBUG_MODE", False),
            patch(
                "planning_agent.main_web.create_today_agent",
                return_value=mock_agent,
            ),
            patch(
                "planning_agent.main_web.build_today_context",
                return_value=_make_mock_context(),
            ),
            patch(
                "planning_agent.main_web.run_extraction",
                side_effect=_fake_extraction,
            ),
        ):
            with TestClient(app) as client:
                client.cookies.update(_session_cookies())
                with client.websocket_connect(
                    "/ws/today"
                ) as ws:
                    ws.receive_json()  # debug_state
                    ws.send_json(
                        {"type": "chat", "content": "go"}
                    )
                    while ws.receive_json().get(
                        "type"
                    ) != "message_done":
                        pass
                # Disconnect by leaving the context manager.

        assert not extraction_calls, (
            "extraction must not fire on /ws/today"
        )


# ── WebSocket: basic chat ─────────────────────────────────


class TestWebSocketChat:
    def test_chat_returns_message(self):
        mock_agent = _make_mock_agent("Here's your plan.")

        with (
            patch(
                "planning_agent.auth.WEB_SECRET",
                _TEST_SECRET,
            ),
            patch("planning_agent.main_web.DEBUG_MODE", False),
            patch(
                "planning_agent.main_web.create_sunday_agent",
                return_value=mock_agent,
            ),
            patch(
                "planning_agent.main_web.build_sunday_context",
                return_value=_make_mock_context(),
            ),
            patch(
                "planning_agent.main_web.run_extraction",
                new_callable=AsyncMock,
            ),
        ):
            with TestClient(app) as client:
                client.cookies.update(_session_cookies())
                with client.websocket_connect("/ws") as ws:
                    ws.receive_json()  # debug_state
                    ws.send_json(
                        {
                            "type": "chat",
                            "content": "Plan my week",
                        }
                    )
                    chunks: list[str] = []
                    while True:
                        data = ws.receive_json()
                        if data["type"] == "chunk":
                            chunks.append(data["content"])
                        elif data["type"] == "message_done":
                            break

        assert "".join(chunks) == "Here's your plan."

    @pytest.mark.parametrize(
        "snapshot",
        [CALENDAR_NEEDS_RECONNECT, CALENDAR_NOT_CONNECTED],
    )
    def test_banner_links_to_calendar_connect(
        self, snapshot: str
    ):
        ctx = _make_mock_context()
        ctx.calendar_snapshot = snapshot
        with (
            patch(
                "planning_agent.auth.WEB_SECRET", _TEST_SECRET
            ),
            patch(
                "planning_agent.main_web.build_sunday_context",
                return_value=ctx,
            ),
            patch(
                "planning_agent.main_web.create_sunday_agent",
                return_value=_make_mock_agent(),
            ),
            patch(
                "planning_agent.main_web.run_extraction",
                new=AsyncMock(),
            ),
            TestClient(
                app, cookies=_session_cookies()
            ) as c,
            c.websocket_connect("/ws") as ws,
        ):
            assert ws.receive_json() == {
                "type": "calendar_reconnect",
                "url": "/calendar/connect",
            }

    def test_agent_run_called_with_user_message(self):
        mock_agent = _make_mock_agent()

        with (
            patch(
                "planning_agent.auth.WEB_SECRET",
                _TEST_SECRET,
            ),
            patch(
                "planning_agent.main_web.create_sunday_agent",
                return_value=mock_agent,
            ),
            patch(
                "planning_agent.main_web.build_sunday_context",
                return_value=_make_mock_context(),
            ),
            patch(
                "planning_agent.main_web.run_extraction",
                new_callable=AsyncMock,
            ),
        ):
            with TestClient(app) as client:
                client.cookies.update(_session_cookies())
                with client.websocket_connect("/ws") as ws:
                    ws.receive_json()  # debug_state
                    ws.send_json(
                        {
                            "type": "chat",
                            "content": "Hello",
                        }
                    )
                    while ws.receive_json().get(
                        "type"
                    ) != "message_done":
                        pass

        call_args = mock_agent.run.call_args
        assert call_args.args[0] == "Hello"

    def test_agent_error_returns_error_message(self):
        mock_agent = MagicMock()
        mock_agent.run = AsyncMock(
            side_effect=RuntimeError("LLM failed")
        )

        with (
            patch(
                "planning_agent.auth.WEB_SECRET",
                _TEST_SECRET,
            ),
            patch("planning_agent.main_web.DEBUG_MODE", False),
            patch(
                "planning_agent.main_web.create_sunday_agent",
                return_value=mock_agent,
            ),
            patch(
                "planning_agent.main_web.build_sunday_context",
                return_value=_make_mock_context(),
            ),
            patch(
                "planning_agent.main_web.run_extraction",
                new_callable=AsyncMock,
            ),
        ):
            with TestClient(app) as client:
                client.cookies.update(_session_cookies())
                with client.websocket_connect("/ws") as ws:
                    ws.receive_json()  # debug_state
                    ws.send_json(
                        {
                            "type": "chat",
                            "content": "Hello",
                        }
                    )
                    data = ws.receive_json()

        assert data["type"] == "error"
        assert "LLM failed" in data["content"]

    def test_debug_state_sent_on_connect(self):
        """First WS message is debug_state with enabled flag."""
        mock_agent = _make_mock_agent()
        with (
            patch(
                "planning_agent.auth.WEB_SECRET",
                _TEST_SECRET,
            ),
            patch(
                "planning_agent.main_web.DEBUG_MODE",
                False,
            ),
            patch(
                "planning_agent.main_web.create_sunday_agent",
                return_value=mock_agent,
            ),
            patch(
                "planning_agent.main_web.build_sunday_context",
                return_value=_make_mock_context(),
            ),
            patch(
                "planning_agent.main_web.run_extraction",
                new_callable=AsyncMock,
            ),
        ):
            with TestClient(app) as client:
                client.cookies.update(_session_cookies())
                with client.websocket_connect("/ws") as ws:
                    data = ws.receive_json()
        assert data == {
            "type": "debug_state",
            "enabled": False,
        }

    def test_unauthenticated_ws_is_rejected(self):
        with TestClient(app) as client:
            with pytest.raises(Exception):
                with client.websocket_connect("/ws"):
                    pass


# ── WebSocket: extraction on disconnect ────────────────────


class TestEndSession:
    @pytest.mark.anyio
    async def test_calls_extraction_with_history(self):
        """end_session calls run_extraction when history
        is non-empty."""
        from planning_agent.main_web import end_session

        mock_extract = AsyncMock()
        history = [{"role": "user", "content": "hi"}]
        with patch(
            "planning_agent.main_web.run_extraction",
            mock_extract,
        ):
            await end_session(history, "abc")
        mock_extract.assert_called_once_with(
            history, session_id="abc",
        )

    @pytest.mark.anyio
    async def test_skips_extraction_with_empty_history(
        self,
    ):
        """end_session skips extraction when history is
        empty."""
        from planning_agent.main_web import end_session

        mock_extract = AsyncMock()
        with patch(
            "planning_agent.main_web.run_extraction",
            mock_extract,
        ):
            await end_session([])
        mock_extract.assert_not_called()


# ── WebSocket: tool confirmation ──────────────────────────


class TestWebSocketConfirm:
    def test_confirm_flow_approved(self):
        """Agent gets True when user approves a tool."""
        confirm_result: list[bool] = []

        async def mock_run(
            msg: str,
            *,
            deps: Any,
            message_history: Any,
            event_stream_handler: Any = None,
            **kwargs: Any,
        ) -> Any:
            call_confirm = mock_run._confirm  # type: ignore[attr-defined]
            result_val = await call_confirm(
                "reschedule_tasks", "task_1"
            )
            confirm_result.append(result_val)

            if event_stream_handler is not None:
                async def _events() -> AsyncIterator[Any]:
                    yield PartDeltaEvent(
                        index=0,
                        delta=TextPartDelta(
                            content_delta="Done."
                        ),
                    )
                await event_stream_handler(None, _events())

            mock_result = MagicMock()
            mock_result.all_messages.return_value = []
            return mock_result

        mock_agent = MagicMock()
        mock_agent.run = mock_run

        # Capture the confirm fn injected into create_agent
        created_agents: list[Any] = []

        def capture_create_agent(
            confirm: Any = None, debug_fn: Any = None
        ) -> Any:
            mock_run._confirm = confirm  # type: ignore[attr-defined]
            created_agents.append(mock_agent)
            return mock_agent

        with (
            patch(
                "planning_agent.auth.WEB_SECRET",
                _TEST_SECRET,
            ),
            patch("planning_agent.main_web.DEBUG_MODE", False),
            patch(
                "planning_agent.main_web.create_sunday_agent",
                side_effect=capture_create_agent,
            ),
            patch(
                "planning_agent.main_web.build_sunday_context",
                return_value=_make_mock_context(),
            ),
            patch(
                "planning_agent.main_web.run_extraction",
                new_callable=AsyncMock,
            ),
        ):
            with TestClient(app) as client:
                client.cookies.update(_session_cookies())
                with client.websocket_connect("/ws") as ws:
                    ws.receive_json()  # debug_state
                    ws.send_json(
                        {
                            "type": "chat",
                            "content": "Plan",
                        }
                    )
                    # Should receive a confirm prompt
                    confirm_msg = ws.receive_json()
                    assert confirm_msg["type"] == "confirm"
                    assert (
                        confirm_msg["tool"]
                        == "reschedule_tasks"
                    )
                    # Approve it
                    ws.send_json(
                        {
                            "type": "confirm_response",
                            "id": confirm_msg["id"],
                            "approved": True,
                        }
                    )
                    # Drain chunks until message_done
                    while ws.receive_json().get(
                        "type"
                    ) != "message_done":
                        pass

        assert confirm_result == [True]

    def test_confirm_flow_denied(self):
        """Agent gets False when user denies a tool."""
        confirm_result: list[bool] = []

        async def mock_run(
            msg: str,
            *,
            deps: Any,
            message_history: Any,
            event_stream_handler: Any = None,
            **kwargs: Any,
        ) -> Any:
            call_confirm = mock_run._confirm  # type: ignore[attr-defined]
            result_val = await call_confirm("add_task", "x")
            confirm_result.append(result_val)

            if event_stream_handler is not None:
                async def _events() -> AsyncIterator[Any]:
                    yield PartDeltaEvent(
                        index=0,
                        delta=TextPartDelta(
                            content_delta="Cancelled."
                        ),
                    )
                await event_stream_handler(None, _events())

            mock_result = MagicMock()
            mock_result.all_messages.return_value = []
            return mock_result

        mock_agent = MagicMock()
        mock_agent.run = mock_run

        def capture_create_agent(
            confirm: Any = None, debug_fn: Any = None
        ) -> Any:
            mock_run._confirm = confirm  # type: ignore[attr-defined]
            return mock_agent

        with (
            patch(
                "planning_agent.auth.WEB_SECRET",
                _TEST_SECRET,
            ),
            patch("planning_agent.main_web.DEBUG_MODE", False),
            patch(
                "planning_agent.main_web.create_sunday_agent",
                side_effect=capture_create_agent,
            ),
            patch(
                "planning_agent.main_web.build_sunday_context",
                return_value=_make_mock_context(),
            ),
            patch(
                "planning_agent.main_web.run_extraction",
                new_callable=AsyncMock,
            ),
        ):
            with TestClient(app) as client:
                client.cookies.update(_session_cookies())
                with client.websocket_connect("/ws") as ws:
                    ws.receive_json()  # debug_state
                    ws.send_json(
                        {
                            "type": "chat",
                            "content": "Add task",
                        }
                    )
                    confirm_msg = ws.receive_json()
                    ws.send_json(
                        {
                            "type": "confirm_response",
                            "id": confirm_msg["id"],
                            "approved": False,
                        }
                    )
                    while ws.receive_json().get(
                        "type"
                    ) != "message_done":
                        pass

        assert confirm_result == [False]


class TestRequireSessionApi:
    def test_raises_401_without_cookie(self):
        from fastapi import HTTPException

        from planning_agent.auth import require_session_api

        class _Req:
            cookies: dict[str, str] = {}

        with pytest.raises(HTTPException) as ei:
            require_session_api(_Req())  # type: ignore[arg-type]
        assert ei.value.status_code == 401
        assert ei.value.detail == "unauthorized"


class TestSettingsRoute:
    def test_settings_page_requires_auth(self):
        with TestClient(
            app, follow_redirects=False
        ) as c:
            resp = c.get("/settings")
        assert resp.status_code in (303, 401)

    def test_settings_page_renders_with_auth(self):
        with patch(
            "planning_agent.auth.WEB_SECRET", _TEST_SECRET
        ):
            client = TestClient(app)
            client.cookies.update(_session_cookies())
            resp = client.get("/settings")
        assert resp.status_code == 200
        body = resp.text.lower()
        assert "settings" in body
        assert "/api/settings/state" in resp.text

    def test_index_links_to_settings(self):
        with patch(
            "planning_agent.auth.WEB_SECRET", _TEST_SECRET
        ):
            client = TestClient(app)
            client.cookies.update(_session_cookies())
            resp = client.get("/")
        assert 'href="/settings"' in resp.text

    def test_today_links_to_settings(self):
        with patch(
            "planning_agent.auth.WEB_SECRET", _TEST_SECRET
        ):
            client = TestClient(app)
            client.cookies.update(_session_cookies())
            resp = client.get("/today")
        assert 'href="/settings"' in resp.text
