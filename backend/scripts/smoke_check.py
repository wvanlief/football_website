"""Check that a running site works. GET requests only, no token.

    python backend/scripts/smoke_check.py                         # production
    python backend/scripts/smoke_check.py http://localhost:8000   # a local server

Standard library only: .github/workflows/smoke-tests.yml installs nothing.
"""
import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

DEFAULT_URL = "https://findfootball.games"
RETRY_FOR = 180  # seconds, shared by all checks: a deploy may still be starting
PAUSE = 15  # seconds between two rounds
TIMEOUT = 15  # seconds, per request
STALE_AFTER = timedelta(hours=4)
EMBEDDED_FEED = r'<script id="initial-fixtures-data" type="application/json">(.*?)</script>'


class CheckFailed(Exception):
    """The site answered, but not with what the check expects."""


def excerpt(text: str) -> str:
    text = " ".join(text.split())
    return text[:200] + "..." if len(text) > 200 else text or "(empty body)"


def get(url: str) -> str:
    # Cloudflare answers 403 to Python's default User-Agent.
    request = urllib.request.Request(url, headers={"User-Agent": "smoke-check/1.0"})
    try:
        response = urllib.request.urlopen(request, timeout=TIMEOUT)
    except urllib.error.HTTPError as error:
        response = error  # also a response, with a status and a body
    with response:
        text = response.read().decode("utf-8", "replace")
    if response.status != 200:
        raise CheckFailed(f"status {response.status}: {excerpt(text)}")
    return text


def parse_json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        raise CheckFailed(f"status 200, but not valid JSON: {excerpt(text)}") from None


def reject_stale(fixtures: list[dict]) -> None:
    cutoff = datetime.now(timezone.utc) - STALE_AFTER
    stale = [
        f"{f['home_team']['name']} - {f['away_team']['name']} ({f['date']})"
        for f in fixtures
        if f["status"] == "Scheduled" and datetime.fromisoformat(f["date"]) < cutoff
    ]
    if stale:
        more = f" and {len(stale) - 3} more" if len(stale) > 3 else ""
        raise CheckFailed(
            f"{len(stale)} Scheduled match(es) kicked off more than 4 hours ago: {', '.join(stale[:3])}{more}"
        )


def count_active_tournaments(base_url: str) -> int:
    competitions = parse_json(get(base_url + "/api/competitions"))
    return sum(t["status"] == "Active" for c in competitions for t in c["tournaments"])


def check_homepage(text: str, base_url: str) -> None:
    """The feed also holds the last 14 days, so a past Scheduled match in it is not shown as upcoming.

    It may be postponed (stored as Scheduled) or lack a result: that is about fresh data, not this check.
    """
    island = re.search(EMBEDDED_FEED, text, re.DOTALL)
    if not island:
        raise CheckFailed(f"status 200, but no embedded feed: {excerpt(text)}")
    fixtures = parse_json(island[1])["fixtures"]
    if not fixtures:
        try:
            active = count_active_tournaments(base_url)
        except Exception as error:
            raise CheckFailed(f"the embedded feed is empty, and /api/competitions failed: {error}") from error
        if active:
            raise CheckFailed(f"the embedded feed is empty while {active} tournament(s) are active")


def check_grouped(text: str, base_url: str) -> None:
    grouped = parse_json(text)
    reject_stale(grouped["today"] + grouped["tomorrow"] + grouped["this_week"])


def check_recommended(text: str, base_url: str) -> None:
    reject_stale(parse_json(text))


def check_json(text: str, base_url: str) -> None:
    parse_json(text)


def check_page(text: str, base_url: str) -> None:
    """The 200 is enough."""


CHECKS = [
    ("homepage and its feed", "/", check_homepage),
    ("fixtures API", "/api/fixtures", check_grouped),
    ("recommended API", "/api/fixtures/recommended", check_recommended),
    # An empty calendar is valid: by default it shows one tournament, which may have no match in the window.
    ("calendar API", "/api/fixtures/calendar", check_json),
    ("competitions API", "/api/competitions", check_json),
    ("bracket page", "/bracket", check_page),
    ("calendar page", "/calendar", check_page),
    ("recommended page", "/recommended", check_page),
]


def find_problem(base_url: str, path: str, check) -> str | None:
    """What is wrong with this page, or None."""
    text = ""
    try:
        text = get(base_url + path)
        check(text, base_url)
    except CheckFailed as error:
        return str(error)
    except Exception as error:  # no answer, or JSON of an unexpected shape
        return f"{type(error).__name__}: {error}" + (f" in {excerpt(text)}" if text else "")
    return None


def run_checks(base_url: str) -> dict[str, str]:
    """Run every check, then retry the failing ones together. Returns the problem of each failed check.

    A round runs in parallel, so that a site that hangs costs one timeout per round and not one per check.
    """
    deadline = time.monotonic() + RETRY_FOR
    pending = CHECKS
    while True:
        with ThreadPoolExecutor(len(CHECKS)) as pool:
            jobs = {name: pool.submit(find_problem, base_url, path, check) for name, path, check in pending}
        problems = {name: job.result() for name, job in jobs.items()}
        pending = [check for check in pending if problems[check[0]]]
        remaining = deadline - time.monotonic()
        if not pending or remaining <= 0:
            return {name: problems[name] for name, _, _ in pending}
        print(f"{len(pending)} of {len(CHECKS)} checks failing, retrying for {remaining:.0f}s more", flush=True)
        time.sleep(min(PAUSE, remaining))


def main(argv: list[str] | None = None) -> int:
    # A team name in a failure must not crash a Windows console.
    sys.stdout.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(description="Check that a running site works.")
    parser.add_argument("base_url", nargs="?", help=f"default: {DEFAULT_URL}")
    base_url = (parser.parse_args(argv).base_url or DEFAULT_URL).rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        parser.error("BASE_URL must start with http:// or https://")

    problems = run_checks(base_url)
    for name, path, _ in CHECKS:
        print(f"{'FAIL' if name in problems else 'ok  '}  {name}: {base_url}{path}")
        if name in problems:
            print(f"      {problems[name]}")
    print(f"{len(problems)} of {len(CHECKS)} checks failed." if problems else f"All {len(CHECKS)} checks passed.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
