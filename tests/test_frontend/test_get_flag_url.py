"""Execute frontend getFlagUrl via Node: it shows the crest the server sent, or a national flag."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from tests.conftest import replica_badge_key, replica_club

SHARED_JS = Path("frontend/js/shared.js")


def _extract_crest_helper_source() -> str:
    src = SHARED_JS.read_text(encoding="utf-8")
    flags_start = src.index("const COUNTRY_FLAGS")
    fn_start = src.index("function getFlagUrl")
    depth = 0
    end = None
    for i, ch in enumerate(src[fn_start:], fn_start):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    if end is None:
        raise AssertionError("could not extract getFlagUrl from shared.js")
    return src[flags_start:end]


def _eval_get_flag_url(target, size="w40"):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to execute getFlagUrl")
    helper = _extract_crest_helper_source()
    harness = (
        helper
        + "\nconst target = "
        + json.dumps(target)
        + ";\nconst size = "
        + json.dumps(size)
        + ";\nprocess.stdout.write(String(getFlagUrl(target, size)));\n"
    )
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as handle:
        handle.write(harness)
        harness_path = handle.name
    try:
        result = subprocess.run(
            [node, harness_path],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        Path(harness_path).unlink(missing_ok=True)
    if result.returncode != 0:
        raise AssertionError(result.stderr or "getFlagUrl harness failed")
    return result.stdout


@pytest.mark.parametrize(
    "target, expected",
    [
        ({"name": "Arsenal", "logo_url": "https://crests.football-data.org/57.png"}, "https://crests.football-data.org/57.png"),
        ({"name": "Club Brugge KV", "logo_url": "/static/badges/569.png", "api_id": 569}, "/static/badges/569.png"),
        ({"name": "Other Provider's Club", "api_id": 99}, "/static/badges/default.png"),
        (
            {"name": "Alaves", "logo_url": "/static/badges/default.png", "api_id": 542},
            "/static/badges/default.png",
        ),
        ({"name": "France", "logo_url": "/static/badges/default.png", "api_id": 2}, "https://flagcdn.com/w40/fr.png"),
        ("England", "https://flagcdn.com/w40/gb-eng.png"),
        ({"name": "Spain"}, "https://flagcdn.com/w40/es.png"),
        (
            {"name": "Legacy", "logo_url": "https://media.api-sports.io/football/teams/7.png", "api_id": 7},
            "https://media.api-sports.io/football/teams/7.png",
        ),
        (None, "/static/badges/default.png"),
    ],
)
def test_get_flag_url_shows_what_the_server_sent(target, expected):
    url = _eval_get_flag_url(target)
    assert url == expected


def test_replica_reported_clubs_getflagurl_uses_stored_badge_source(replica_db):
    """Issue 27: getFlagUrl must use each replica club's stored badge key."""
    pairs = (
        ("Sparta Praha", "Besiktas"),
        ("Dinamo Zagreb", "Gent"),
    )
    for club_name, other_name in pairs:
        club = replica_club(replica_db, club_name)
        other = replica_club(replica_db, other_name)
        club_key = replica_badge_key(club)
        other_key = replica_badge_key(other)
        assert club_key
        assert other_key
        assert club_key != other_key
        payload = {"name": club.name, "logo_url": club.badge_url, "api_id": club.api_id}
        url = _eval_get_flag_url(payload)
        assert club_key in url
        assert other_key not in url

    qarabag = replica_club(replica_db, "Qarabag")
    qarabag_key = replica_badge_key(qarabag)
    assert qarabag_key
    url = _eval_get_flag_url(
        {"name": qarabag.name, "logo_url": qarabag.badge_url, "api_id": qarabag.api_id}
    )
    assert url != "/static/badges/default.png"
    assert qarabag_key in url
