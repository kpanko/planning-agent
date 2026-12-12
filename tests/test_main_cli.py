from rich.console import Console

from planning_agent.main_cli import _confirm_line


def test_confirm_line_prints_brackets_in_titles_as_text():
    console = Console(record=True, width=200)
    detail = 'Complete "Prepare [/bold] report [b]"'
    console.print(_confirm_line("complete_task", detail))
    assert detail in console.export_text()


def test_confirm_line_without_detail():
    console = Console(record=True, width=200)
    console.print(_confirm_line("get_projects"))
    assert console.export_text().strip() == "tool: get_projects"
