"""The production smoke test must alert on a broken site, and only then (#89)."""
import json
import re
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.routers import pages
from backend.scripts import smoke_check

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "smoke-tests.yml"


def _match(hours_ago: float, status: str = "Scheduled") -> dict:
    kickoff = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return {
        "home_team": {"name": "Beşiktaş"}, "away_team": {"name": "Rizespor"},
        "date": kickoff.isoformat(), "status": status,
    }


class Site:
    """A local web server. ``answers`` maps a path to its answers in order; the last one repeats."""

    def __init__(self, monkeypatch):
        self.monkeypatch = monkeypatch
        self.requests = []
        self.answers = {path: [(200, "<html></html>")] for path in ("/bracket", "/calendar", "/recommended")}
        self.set_feed([_match(-24)])
        self.set_json("/api/fixtures", {"today": [], "tomorrow": [_match(-24)], "this_week": [], "finished": []})
        self.set_json("/api/fixtures/recommended", [_match(-24)])
        self.set_json("/api/fixtures/calendar", [])
        self.set_tournament("Active")

    def set_json(self, path, data):
        self.answers[path] = [(200, json.dumps(data))]

    def set_feed(self, fixtures):
        # The app's own homepage, so a change to the embedded feed shows here before it shows in production.
        feed = {"updated_at": "", "total_fixtures": len(fixtures), "fixtures": fixtures}
        self.monkeypatch.setattr(pages, "load_precalculated_feed_cache", lambda: feed)
        self.answers["/"] = [(200, pages.get_index(db=None).body.decode())]

    def set_tournament(self, status):
        self.set_json("/api/competitions", [{"name": "Süper Lig", "tournaments": [{"status": status}]}])


@pytest.fixture
def clock(monkeypatch):
    """Time that moves only when the script sleeps."""
    clock = SimpleNamespace(now=0.0, sleeps=[])

    def sleep(seconds):
        clock.sleeps.append(seconds)
        clock.now += seconds

    monkeypatch.setattr(smoke_check, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    return clock


@pytest.fixture
def site(monkeypatch, clock):
    site = Site(monkeypatch)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            site.requests.append(self.path)
            answers = site.answers[self.path]
            status, body = answers.pop(0) if len(answers) > 1 else answers[0]
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    site.url = f"http://127.0.0.1:{server.server_port}"
    yield site
    server.shutdown()
    server.server_close()


def test_healthy_site_passes_with_one_request_per_check(site, clock, capsys):
    assert smoke_check.main([site.url + "/"]) == 0
    assert sorted(site.requests) == sorted(path for _, path, _ in smoke_check.CHECKS)
    assert clock.sleeps == []
    assert "All 8 checks passed." in capsys.readouterr().out


def test_empty_feed_fails_while_a_tournament_is_active(site):
    site.set_feed([])
    assert smoke_check.run_checks(site.url) == {
        "homepage and its feed": "the embedded feed is empty while 1 tournament(s) are active"
    }


def test_empty_feed_passes_without_an_active_tournament(site):
    site.set_feed([])
    site.set_tournament("Completed")
    assert smoke_check.run_checks(site.url) == {}


def test_empty_feed_fails_when_the_tournaments_are_unknown(site):
    site.set_feed([])
    site.answers["/api/competitions"] = [(500, "boom")]
    problems = smoke_check.run_checks(site.url)
    assert problems["homepage and its feed"] == (
        "the embedded feed is empty, and /api/competitions failed: status 500: boom"
    )
    assert problems["competitions API"] == "status 500: boom"


def test_homepage_without_the_embedded_feed_fails(site):
    site.answers["/"] = [(200, "<html>Welcome</html>")]
    assert smoke_check.run_checks(site.url) == {
        "homepage and its feed": "status 200, but no embedded feed: <html>Welcome</html>"
    }


def _put_in_group(group):
    def put(site, match):
        grouped = {"today": [], "tomorrow": [], "this_week": [], "finished": []}
        site.set_json("/api/fixtures", {**grouped, group: [match]})
    return put


def _put_in_recommended(site, match):
    site.set_json("/api/fixtures/recommended", [match])


UPCOMING_LISTS = pytest.mark.parametrize("put, check", [
    pytest.param(_put_in_group("today"), "fixtures API", id="today"),
    pytest.param(_put_in_group("tomorrow"), "fixtures API", id="tomorrow"),
    pytest.param(_put_in_group("this_week"), "fixtures API", id="this week"),
    pytest.param(_put_in_recommended, "recommended API", id="recommended"),
])


@UPCOMING_LISTS
def test_stale_scheduled_match_fails_in_every_upcoming_list(site, put, check):
    put(site, _match(4.1))
    problems = smoke_check.run_checks(site.url)
    assert list(problems) == [check]
    assert "1 Scheduled match(es) kicked off more than 4 hours ago: Beşiktaş - Rizespor (" in problems[check]


@UPCOMING_LISTS
@pytest.mark.parametrize("hours_ago, status", [(3.9, "Scheduled"), (30, "Live"), (30, "Finished")])
def test_recent_kickoff_or_other_status_passes(site, put, check, hours_ago, status):
    put(site, _match(hours_ago, status))
    assert smoke_check.run_checks(site.url) == {}


def test_past_match_without_a_result_in_the_embedded_feed_passes(site):
    # The feed keeps 14 past days, and a postponed match stays Scheduled there. The page does not show it.
    site.set_feed([_match(30), _match(-24)])
    assert smoke_check.run_checks(site.url) == {}


def test_every_failure_is_reported_with_its_url_and_what_came_back(site, capsys):
    site.answers["/bracket"] = [(500, "Internal Server Error")]
    site.answers["/api/fixtures/calendar"] = [(200, "<html>\nMaintenance")]
    site.set_json("/api/fixtures", {"detail": "moved"})

    assert smoke_check.main([site.url]) == 1

    output = capsys.readouterr().out
    assert f"FAIL  bracket page: {site.url}/bracket\n      status 500: Internal Server Error" in output
    assert (
        f"FAIL  calendar API: {site.url}/api/fixtures/calendar\n"
        "      status 200, but not valid JSON: <html> Maintenance"
    ) in output
    assert f"FAIL  fixtures API: {site.url}/api/fixtures\n      KeyError: 'today' in {{\"detail\": \"moved\"}}" in output
    assert "3 of 8 checks failed." in output


def test_only_the_failing_check_is_retried_until_it_passes(site, clock):
    site.answers["/bracket"] = [(502, "starting"), (502, "starting"), (200, "ok")]
    assert smoke_check.run_checks(site.url) == {}
    assert clock.sleeps == [smoke_check.PAUSE] * 2
    assert site.requests.count("/bracket") == 3
    assert site.requests.count("/") == 1


def test_a_dead_site_fails_every_check_after_three_minutes(monkeypatch, clock):
    def refuse(request, timeout):
        assert timeout == smoke_check.TIMEOUT
        raise ConnectionRefusedError("nobody listens")

    monkeypatch.setattr(smoke_check.urllib.request, "urlopen", refuse)
    problems = smoke_check.run_checks("http://localhost")
    assert len(problems) == len(smoke_check.CHECKS)
    assert set(problems.values()) == {"ConnectionRefusedError: nobody listens"}
    assert clock.now == 180


def test_the_url_defaults_to_production_and_needs_a_scheme(monkeypatch):
    urls = []
    monkeypatch.setattr(smoke_check, "run_checks", lambda url: urls.append(url) or {})
    # The workflow passes an empty argument when nobody typed a URL.
    assert smoke_check.main([]) == smoke_check.main([""]) == 0
    assert urls == ["https://findfootball.games"] * 2
    with pytest.raises(SystemExit):
        smoke_check.main(["localhost:8000"])


# The workflow file, read as text: PyYAML is not a dependency.

def _workflow_block(key: str) -> str:
    return re.search(rf"^{key}:\n((?:[ ].*\n|\n)+)", WORKFLOW.read_text(encoding="utf-8"), re.MULTILINE)[1]


def test_workflow_has_only_the_two_permissions_it_needs():
    assert _workflow_block("permissions").split() == ["contents:", "read", "issues:", "write"]
    assert WORKFLOW.read_text(encoding="utf-8").count("permissions:") == 1


def test_workflow_runs_after_a_deploy_daily_and_by_hand():
    triggers = re.findall(r"^  (\w+):", _workflow_block("on"), re.MULTILINE)
    assert triggers == ["deployment_status", "schedule", "workflow_dispatch"]


def test_workflow_uses_no_secret_and_no_expression_inside_a_command():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "secrets." not in text
    commands = [line for line in text.splitlines() if line.strip().startswith("run:")]
    assert len(commands) == 2
    assert not any("${{" in line or line.rstrip().endswith(("|", ">", "-")) for line in commands)
