from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import event

from backend.cli import main
from backend.database import ExternalTeamMapping, Team
from backend.services.ingestion.team_resolver import TeamResolver

from tests.conftest import replica_badge_key, replica_club
from tests.page import match, run_page, team

API_SPORTS_CREST_CDN = "https://media.api-sports.io/football/teams/"


@pytest.mark.parametrize("page_name, path, matches_from", [
    ("group.html", "/group/A", "/api/group/A"),
    ("recommended.html", "/recommended", "/api/fixtures/recommended"),
])
def test_match_cards_show_the_crests_the_server_sent(page_name, path, matches_from):
    """A page that passes only the club's name to the crest helper shows the default badge."""
    kickoff = datetime(2026, 9, 16, 19, 0, tzinfo=timezone.utc)
    clubs = team("Ajax", logo_url="https://crests.example/ajax.png"), team("PSV", logo_url="/static/badges/197.png")
    matches = [match(1, *clubs, kickoff)]
    shown = run_page(page_name, """
        return document.querySelector('main').querySelectorAll('img').map((image) => image.src);
    """, path=path, fetch={
        matches_from: {"standings": [], "fixtures": matches} if page_name == "group.html" else matches,
        "/api/bracket": {"bracket": {"r32": []}},
    })
    assert shown == [club["logo_url"] for club in clubs]


def test_the_browser_never_builds_a_provider_crest_url():
    """#230: only the server knows which provider a club id belongs to."""
    for path in Path("frontend/js").glob("*.js"):
        source = path.read_text(encoding="utf-8")
        assert "api-sports.io" not in source, path
        assert "api_id" not in source, path


def test_team_badge_url_prefers_http_crest_then_api_sports_cdn():
    arsenal = Team(name="Arsenal", logo_url="https://crests.football-data.org/57.png", api_id=42)
    assert arsenal.badge_url == "https://crests.football-data.org/57.png"

    brugge = Team(name="Club Brugge KV", api_id=569, team_type="Club", logo_url="/static/badges/569.png")
    assert brugge.badge_url == f"{API_SPORTS_CREST_CDN}569.png"

    cached = Team(name="Cached Club", api_id=99, team_type="Club")
    assert cached.badge_url == f"{API_SPORTS_CREST_CDN}99.png"

    england = Team(name="England", country_code="GB", team_type="National")
    assert england.badge_url == "https://flagcdn.com/w80/gb.png"

    two_letter_club = Team(name="HB", country_code="HB", team_type="Club")
    assert two_letter_club.badge_url == "/static/badges/default.png"

    unknown = Team(name="Unknown")
    assert unknown.badge_url == "/static/badges/default.png"

    legacy = Team(
        name="Legacy CDN Club",
        api_id=7,
        logo_url="https://media.api-sports.io/football/teams/7.png",
    )
    assert legacy.badge_url == f"{API_SPORTS_CREST_CDN}7.png"


def _mapped_team(db, name, *ids, team_type="Club", **fields):
    team = Team(name=name, team_type=team_type, **fields)
    db.add(team)
    db.flush()
    for provider, external_id in ids:
        db.add(ExternalTeamMapping(team_id=team.id, provider_name=provider, external_id=external_id))
        db.flush()
    db.expire_all()
    return team


def test_only_an_api_football_id_builds_an_api_football_crest(db_session):
    """#230: the id in the crest URL comes from the provider's mapping row."""
    mapped = _mapped_team(db_session, "Buxton", ("highlightly", "6558590"), ("football_api", "7706"))
    assert mapped.badge_url == f"{API_SPORTS_CREST_CDN}7706.png"

    contradicted = _mapped_team(db_session, "Leixoes", ("football_api", "244"), api_id=999)
    assert contradicted.badge_url == f"{API_SPORTS_CREST_CDN}244.png"

    merged = _mapped_team(db_session, "Vitoria SC", ("football_api", "224"), ("football_api", "9224"))
    assert merged.badge_url == f"{API_SPORTS_CREST_CDN}224.png"

    other_providers = _mapped_team(db_session, "Annan Athletic", ("highlightly", "1"), ("football_data", "2"))
    assert other_providers.badge_url == "/static/badges/default.png"

    france = _mapped_team(db_session, "France", ("football_api", "2"), team_type="National", country_code="FRA")
    assert france.badge_url == "/static/badges/default.png"  # The page shows the flag by name.


def test_another_providers_id_is_not_stored_as_an_api_football_id(db_session):
    """#230: Football-Data's club 57 is Arsenal; API-Football's club 57 is another club."""
    resolve = TeamResolver().resolve
    ipswich = _mapped_team(db_session, "Ipswich", api_id=57)

    arsenal = resolve(db_session, "football_data", "Arsenal", external_id=57, api_id=57)
    assert arsenal is not ipswich
    assert arsenal.api_id is None
    assert arsenal.badge_url == "/static/badges/default.png"

    roma = resolve(db_session, "football_api", "Roma", external_id=497, api_id=497)
    db_session.expire_all()
    assert roma.api_id == 497
    assert roma.badge_url == f"{API_SPORTS_CREST_CDN}497.png"


def test_no_command_replaces_a_crest_with_an_undeployed_file():
    """#230: cache-badges pointed logo_url, a good remote crest included, at a file Railway loses."""
    with pytest.raises(SystemExit) as stopped:
        main(["cache-badges"])
    assert stopped.value.code == 2


def test_crests_cost_no_query_per_team(db_session):
    for number in range(1, 6):
        _mapped_team(db_session, f"Club {number}", ("football_api", str(number)))
    statements = []
    engine = db_session.get_bind()
    listener = lambda *args: statements.append(args[2])  # noqa: E731
    event.listen(engine, "before_cursor_execute", listener)
    try:
        crests = {team.badge_url for team in db_session.query(Team).filter(Team.name.like("Club %"))}
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    assert crests == {f"{API_SPORTS_CREST_CDN}{number}.png" for number in range(1, 6)}
    assert len(statements) == 1


def test_reported_clubs_keep_their_own_badge_ids(replica_db):
    """Issue 27: replica rows must not share another club's stored badge key."""
    sparta = replica_club(replica_db, "Sparta Praha")
    besiktas = replica_club(replica_db, "Besiktas")
    zagreb = replica_club(replica_db, "Dinamo Zagreb")
    gent = replica_club(replica_db, "Gent")
    qarabag = replica_club(replica_db, "Qarabag")

    sparta_key = replica_badge_key(sparta)
    besiktas_key = replica_badge_key(besiktas)
    zagreb_key = replica_badge_key(zagreb)
    gent_key = replica_badge_key(gent)
    qarabag_key = replica_badge_key(qarabag)

    assert sparta_key
    assert besiktas_key
    assert zagreb_key
    assert gent_key
    assert qarabag_key
    assert sparta_key != besiktas_key
    assert zagreb_key != gent_key
    assert sparta_key in sparta.badge_url
    assert besiktas_key not in sparta.badge_url
    assert zagreb_key in zagreb.badge_url
    assert gent_key not in zagreb.badge_url
    assert qarabag.badge_url != "/static/badges/default.png"
    assert qarabag_key in qarabag.badge_url


def test_logo_only_alias_does_not_borrow_another_clubs_crest(replica_db):
    """Adjacent case: a draw-name replica row keeps its own stored crest path."""
    orphan = replica_club(replica_db, "Sparta Prague")
    besiktas = replica_club(replica_db, "Besiktas")
    orphan_key = replica_badge_key(orphan)
    besiktas_key = replica_badge_key(besiktas)
    assert orphan.logo_url
    assert orphan.badge_url == orphan.logo_url or (orphan_key and orphan_key in orphan.badge_url)
    assert besiktas_key
    assert besiktas_key not in (orphan.logo_url or "")
    if orphan.api_id is None:
        assert orphan.badge_url == orphan.logo_url
