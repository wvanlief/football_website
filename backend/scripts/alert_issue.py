"""Report a failing check in one GitHub issue, and close it when the check passes again.

    python backend/scripts/alert_issue.py TITLE OUTCOME REPORT_FILE

OUTCOME is the ``outcome`` of the step that ran the check: "success" closes the
open alert, anything else opens it or comments on it. The title identifies the
alert, so each check needs its own. Runs in GitHub Actions with ``GH_TOKEN`` set
and the ``issues: write`` permission.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

BOT = "github-actions[bot]"
MAX_REPORT = 6000  # characters


def gh(*args: str, stdin: str | None = None) -> str:
    result = subprocess.run(
        ["gh", *args], input=stdin, stdout=subprocess.PIPE, check=True, text=True, encoding="utf-8"
    )
    return result.stdout


def find_open_alert(repo: str, title: str) -> str | None:
    """Anyone can open an issue with this title, so the author must be the workflow bot."""
    issues = json.loads(gh("api", f"repos/{repo}/issues?state=open&per_page=100&creator=github-actions%5Bbot%5D"))
    for issue in issues:
        if issue["title"] == title and issue["user"]["login"] == BOT and "pull_request" not in issue:
            return str(issue["number"])
    return None


def code_block(text: str) -> str:
    """The end of the text, behind a fence longer than any backticks in it, so it cannot close the block."""
    text = text.strip()[-MAX_REPORT:] or "(no output)"
    longest = max(map(len, re.findall("`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"


def main(title: str, outcome: str, report_file: str) -> None:
    repo = os.environ["GITHUB_REPOSITORY"]
    run_url = f"{os.environ['GITHUB_SERVER_URL']}/{repo}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    alert = find_open_alert(repo, title)

    if outcome == "success":
        if alert:
            gh("issue", "close", alert, "--repo", repo, "--comment", f"The check passes again: {run_url}")
        return

    report = Path(report_file)
    output = report.read_text(encoding="utf-8", errors="replace") if report.exists() else ""
    body = f"The check failed: {run_url}\n\n{code_block(output)}\n"
    if alert:
        gh("issue", "comment", alert, "--repo", repo, "--body-file", "-", stdin=body)
    else:
        owner = os.environ["GITHUB_REPOSITORY_OWNER"]
        gh("issue", "create", "--repo", repo, "--title", title, "--assignee", owner, "--body-file", "-", stdin=body)


if __name__ == "__main__":
    main(*sys.argv[1:])
