"""Tests for the planning notes served to Claude at /mcp."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest
from fastmcp import FastMCP
from itsdangerous import URLSafeTimedSerializer
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel
from starlette.testclient import TestClient

from planning_agent import notes_mcp
from planning_agent.main_web import app
from planning_agent.nudge_tools import (
    build_nudge_toolset,
    without_hidden_tools,
)
from planning_context.observations import write_observations
from planning_context.rules import read_rules, write_rules

_SECRET = "test-secret-for-tests"
_READS = {
    "get_values_doc",
    "get_rules",
    "get_observations",
    "get_recent_conversations",
    "get_fuzzy_recurring_task",
    "get_due_soon_fuzzy",
}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PLANNING_AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("planning_agent.auth.WEB_SECRET", _SECRET)
    with TestClient(app) as c:
        yield c


def _sign_in(client: TestClient) -> None:
    signer = URLSafeTimedSerializer(_SECRET)
    client.cookies.set("pa_session", signer.dumps("test@example.com"))


def _call(
    client: TestClient,
    method: str,
    params: dict[str, Any],
    key: str | None,
):
    headers = {"Accept": "application/json, text/event-stream"}
    if key is not None:
        headers["Authorization"] = f"Bearer {key}"
    return client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params,
        },
        headers=headers,
    )


def _tool(client: TestClient, key: str, name: str, **args: Any) -> str:
    r = _call(
        client, "tools/call", {"name": name, "arguments": args}, key
    )
    assert r.status_code == 200, r.text
    return r.json()["result"]["content"][0]["text"]


def test_every_request_needs_the_key(client):
    # No key was made: nothing gets in, an empty one included.
    for key in (None, "", "guess"):
        assert _call(client, "tools/list", {}, key).status_code == 401
    key = notes_mcp.create_key()
    for wrong in (None, "", "guess", key + "x"):
        assert _call(client, "tools/list", {}, wrong).status_code == 401
    assert _call(client, "tools/list", {}, key).status_code == 200


def test_the_web_session_is_not_a_key(client):
    notes_mcp.create_key()
    _sign_in(client)
    assert _call(client, "tools/list", {}, None).status_code == 401


def test_reads_and_updates_the_same_notes(client):
    write_rules("- an invented rule\n")
    key = notes_mcp.create_key()
    assert "an invented rule" in _tool(client, key, "get_rules")
    _tool(client, key, "update_rules", content="- another rule\n")
    assert read_rules() == "- another rule\n"


@pytest.mark.parametrize(
    "tool", ["update_rules", "update_values_doc", "update_observations"]
)
def test_an_empty_document_does_not_erase_the_notes(client, tool):
    from planning_context.values import write_values

    write_rules("- r\n")
    write_values("- v\n")
    write_observations("- o\n")
    key = notes_mcp.create_key()
    assert "nothing was saved" in _tool(client, key, tool, content=" \n")
    read = tool.replace("update_", "get_")
    assert "- " in _tool(client, key, read)


def test_only_the_reading_tools_are_marked_read_only(client):
    key = notes_mcp.create_key()
    tools = _call(client, "tools/list", {}, key).json()["result"]["tools"]
    marked = {
        t["name"]
        for t in tools
        if (t.get("annotations") or {}).get("readOnlyHint")
    }
    assert marked == _READS
    assert len(tools) > len(_READS)


def test_settings_makes_replaces_and_removes_the_key(client, tmp_path):
    assert client.post("/api/settings/mcp-key").status_code == 401
    _sign_in(client)

    def created() -> str | None:
        state = client.get("/api/settings/state").json()
        return state["mcp"]["key_created"]

    assert created() is None
    first = client.post("/api/settings/mcp-key").json()["key"]
    assert created() is not None
    assert first not in (tmp_path / "mcp" / "key.json").read_text()

    second = client.post("/api/settings/mcp-key").json()["key"]
    assert _call(client, "tools/list", {}, first).status_code == 401
    assert _call(client, "tools/list", {}, second).status_code == 200

    assert client.delete("/api/settings/mcp-key").status_code == 200
    assert created() is None
    assert _call(client, "tools/list", {}, second).status_code == 401


def test_only_the_allowed_account_manages_the_key(client, monkeypatch):
    _sign_in(client)
    monkeypatch.setattr(
        "planning_agent.auth.ALLOWED_GOOGLE_EMAIL", "new@example.com"
    )
    assert client.post("/api/settings/mcp-key").status_code == 403
    assert client.delete("/api/settings/mcp-key").status_code == 403


@pytest.mark.parametrize(
    "damaged", [b"\xff\xfe", b"[]", b'{"sha256": 5}', b"{"]
)
def test_a_damaged_key_file_is_no_key(client, tmp_path, damaged):
    key = notes_mcp.create_key()
    (tmp_path / "mcp" / "key.json").write_bytes(damaged)
    assert _call(client, "tools/list", {}, key).status_code == 401
    _sign_in(client)
    assert client.get("/api/settings/state").status_code == 200


def test_the_notes_history_leaves_the_key_out(client, tmp_path):
    notes_mcp.create_key()
    write_rules("- r\n")
    tracked = subprocess.run(
        ["git", "ls-files"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert "rules.md" in tracked
    assert not [f for f in tracked if f.startswith("mcp")]


@pytest.mark.anyio
async def test_the_agent_does_not_see_nudges_planning_guide():
    server = FastMCP("fake-nudge")

    @server.tool()
    def get_planning_guide(guide: str) -> str:
        return guide

    @server.tool()
    def get_projects() -> str:
        return "[inbox] Inbox"

    async def confirm(name: str, detail: str) -> bool:
        return True

    model = TestModel()
    agent = Agent(
        model,
        toolsets=[
            without_hidden_tools(
                build_nudge_toolset(
                    confirm, None, client=server, token=None
                )
            )
        ],
    )
    await agent.run("hi")
    params = model.last_model_request_parameters
    assert params is not None
    assert [t.name for t in params.function_tools] == ["get_projects"]
