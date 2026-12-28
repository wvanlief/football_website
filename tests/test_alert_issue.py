"""One open issue per failing check, closed when the check passes again (#89)."""
import json
import re
from types import SimpleNamespace

import pytest

from backend.scripts import alert_issue

TITLE = "Production smoke test failing"
RUN_URL = "https://github.com/someone/site/actions/runs/42"


class FakeGitHub:
    """Stands in for the ``gh`` command and keeps the issues it is asked to change."""

    def __init__(self):
        self.issues = []
        self.writes = []

    def add_issue(self, title=TITLE, login="github-actions[bot]", **extra):
        self.issues.append({"number": len(self.issues) + 1, "title": title, "user": {"login": login}, **extra})

    def run(self, command, input=None, **kwargs):
        assert command[0] == "gh" and kwargs["check"]
        if command[1] == "api":
            assert "state=open" in command[2]
            return SimpleNamespace(stdout=json.dumps(self.issues))
        action = command[2]
        self.writes.append((action, command[3:], input))
        if action == "create":
            self.add_issue(command[command.index("--title") + 1])
        elif action == "close":
            self.issues = [issue for issue in self.issues if str(issue["number"]) != command[3]]
        return SimpleNamespace(stdout="")


@pytest.fixture
def github(monkeypatch):
    github = FakeGitHub()
    monkeypatch.setattr(alert_issue.subprocess, "run", github.run)
    monkeypatch.setenv("GITHUB_REPOSITORY", "someone/site")
    monkeypatch.setenv("GITHUB_REPOSITORY_OWNER", "someone")
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    return github


@pytest.fixture
def report(tmp_path):
    path = tmp_path / "smoke.txt"
    path.write_text("FAIL  bracket page: status 500\n", encoding="utf-8")
    return str(path)


def test_opens_once_then_comments_then_closes(github, report):
    for outcome in ("failure", "failure", "success", "success"):
        alert_issue.main(TITLE, outcome, report)

    (opened, open_args, body), (commented, comment_args, comment), (closed, close_args, _) = github.writes
    assert (opened, commented, closed) == ("create", "comment", "close")
    assert open_args[open_args.index("--assignee") + 1] == "someone"
    assert comment_args[0] == close_args[0] == "1"
    assert RUN_URL in close_args[-1]
    for text in (body, comment):
        assert RUN_URL in text and "FAIL  bracket page: status 500" in text


def test_healthy_run_without_an_alert_does_nothing(github, report):
    github.add_issue("Another title")
    alert_issue.main(TITLE, "success", report)
    assert github.writes == []


@pytest.mark.parametrize("extra", [{"login": "a-stranger"}, {"pull_request": {}}])
def test_ignores_the_same_title_from_someone_else_or_on_a_pull_request(github, report, extra):
    github.add_issue(**extra)
    alert_issue.main(TITLE, "success", report)
    assert github.writes == []
    alert_issue.main(TITLE, "failure", report)
    assert [action for action, _, _ in github.writes] == ["create"]


def test_alerts_when_the_check_left_no_output(github, tmp_path):
    alert_issue.main(TITLE, "failure", str(tmp_path / "missing.txt"))
    assert "(no output)" in github.writes[0][2]


def test_site_text_is_shortened_and_cannot_leave_the_code_block():
    block = alert_issue.code_block("old " * 5000 + "\n`````\n@someone Closes #1\n~~~\nthe end")
    first, *inside, last = block.split("\n")
    assert first == "``````text" and last == "``````"
    assert not any(re.fullmatch(r"\s*`{6,}\s*", line) for line in inside)
    assert inside[-1] == "the end"
    assert len(block) < 6100
