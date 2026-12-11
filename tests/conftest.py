import os
import subprocess

from todoist_api_python.models import Duration, Task, Due


def _last_subject(data_dir: "str | os.PathLike[str]") -> str:
    out = subprocess.run(
        ["git", "log", "-1", "--format=%s"],
        cwd=data_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def create_task(
    id,
    content,
    priority=1,
    due_date_str=None,
    is_recurring=False,
    due_string=None,
    due_datetime_str=None,
    duration=None,
):
    due = None
    if due_date_str:
        if not due_string:
            due_string = (
                f"every day starting {due_date_str}"
                if is_recurring
                else due_date_str
            )
        due = Due(
            string=due_string,
            date=due_datetime_str or due_date_str,
            is_recurring=is_recurring,
            timezone=None,
        )

    return Task(
        id=id,
        content=content,
        priority=priority,
        due=due,
        assignee_id=None,
        assigner_id=None,
        completed_at=None,
        created_at='2024-01-01T12:00:00Z',
        updated_at='2024-01-01T12:00:00Z',
        creator_id='1',
        description='',
        labels=[],
        order=0,
        parent_id=None,
        project_id='1',
        section_id=None,
        deadline=None,
        duration=duration,
        is_collapsed=False,
    )


import pytest


@pytest.fixture(autouse=True)
def _todoist_backend_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests on the Todoist path even when a developer's
    .env sets NUDGE_API_TOKEN. Nudge tests patch it back on."""
    import planning_agent.agent as agent_mod
    import planning_agent.config as config_mod
    import planning_agent.context as context_mod
    import planning_agent.replan_today as replan_mod

    for mod in (config_mod, context_mod, agent_mod, replan_mod):
        monkeypatch.setattr(mod, "NUDGE_API_TOKEN", "")
