from datetime import datetime
from backend.database import Team, Fixture, Competition, Tournament, TournamentTeam, FixtureDependency
from backend.services.knockout import propagate_knockout_fixtures
from backend.services.settling import settle_result
from backend.services.queries import evaluate_nations_league_promotions
from backend.services.standings import calculate_standings
from backend.crud.team import get_teams_by_group

def test_two_legged_tie_propagation(db_session):
    # Setup Cup Competition and Tournament
    comp = Competition(name="Copa del Rey", type="Cup", format_engine="cup")
    db_session.add(comp)
    db_session.flush()
    tourney = Tournament(competition_id=comp.id, season_name="2025/26")
    db_session.add(tourney)
    db_session.flush()

    # Teams
    t1 = Team(name="Real Madrid", elo=1900)
    t2 = Team(name="Barcelona", elo=1880)
    t3 = Team(name="Atletico Madrid", elo=1800)
    db_session.add_all([t1, t2, t3])
    db_session.flush()

    # Two-legged fixtures (Semi-final)
    # Leg 1: Barcelona (Home) vs Real Madrid (Away)
    f_leg1 = Fixture(
        tournament_id=tourney.id,
        home_team_id=t2.id,
        away_team_id=t1.id,
        stage="Semi-final",
        status="Finished",
        home_score=2,
        away_score=1,
        leg_number=1,
        date_utc=datetime.fromisoformat("2026-02-01T20:00:00")
    )
    # Leg 2: Real Madrid (Home) vs Barcelona (Away)
    f_leg2 = Fixture(
        tournament_id=tourney.id,
        home_team_id=t1.id,
        away_team_id=t2.id,
        stage="Semi-final",
        status="Finished",
        home_score=3,
        away_score=1,
        leg_number=2,
        date_utc=datetime.fromisoformat("2026-02-08T20:00:00")
    )
    # Final placeholder fixture
    f_final = Fixture(
        tournament_id=tourney.id,
        home_team_placeholder="Winner SF",
        stage="Final",
        status="Scheduled",
        date_utc=datetime.fromisoformat("2026-05-01T20:00:00")
    )
    db_session.add_all([f_leg1, f_leg2, f_final])
    db_session.flush()

    # Fixture dependency
    dep = FixtureDependency(
        source_fixture_id=f_leg2.id,
        target_fixture_id=f_final.id,
        slot="home",
        result_type="winner"
    )
    db_session.add(dep)
    db_session.commit()

    # Barcelona won leg 1: 2-1
    # Real Madrid won leg 2: 3-1
    # Aggregate score: Real Madrid 4 - 3 Barcelona. Real Madrid should propagate!
    propagate_knockout_fixtures(db_session)
    db_session.commit()
    
    # Reload final fixture
    db_session.refresh(f_final)
    assert f_final.home_team_id == t1.id  # Real Madrid


def test_two_legged_tie_same_orientation_propagation(db_session):
    comp = Competition(name="Same Orientation Cup", type="Cup", format_engine="cup")
    db_session.add(comp)
    db_session.flush()
    tourney = Tournament(competition_id=comp.id, season_name="2025/26")
    db_session.add(tourney)
    db_session.flush()
    team_a = Team(name="Same A", elo=1900)
    team_b = Team(name="Same B", elo=1800)
    db_session.add_all([team_a, team_b])
    db_session.flush()
    leg1 = Fixture(
        tournament_id=tourney.id,
        home_team_id=team_a.id,
        away_team_id=team_b.id,
        stage="Semi-final",
        status="Finished",
        home_score=2,
        away_score=0,
        leg_number=1,
        date_utc=datetime.fromisoformat("2026-02-01T20:00:00"),
    )
    leg2 = Fixture(
        tournament_id=tourney.id,
        home_team_id=team_a.id,
        away_team_id=team_b.id,
        stage="Semi-final",
        status="Finished",
        home_score=0,
        away_score=1,
        leg_number=2,
        date_utc=datetime.fromisoformat("2026-02-08T20:00:00"),
    )
    final = Fixture(
        tournament_id=tourney.id,
        home_team_placeholder="Winner SF",
        stage="Final",
        status="Scheduled",
        date_utc=datetime.fromisoformat("2026-05-01T20:00:00"),
    )
    db_session.add_all([leg1, leg2, final])
    db_session.flush()
    db_session.add(FixtureDependency(
        source_fixture_id=leg2.id,
        target_fixture_id=final.id,
        slot="home",
        result_type="winner",
    ))
    db_session.commit()

    propagate_knockout_fixtures(db_session)
    db_session.commit()

    db_session.refresh(final)
    assert final.home_team_id == team_a.id


def _settle_two_legged_semi(db_session, leg1_score, leg2_score, *, leg2_penalties=None, with_leg1=True):
    """Settle a two-legged semi-final through settle_result, then propagate it.

    Team A hosts leg 1 and team B hosts leg 2. Each score is (home, away) for
    that leg. ``leg2_penalties`` is (home, away) for a shootout after leg 2.
    Returns (team_a, team_b, final) after propagation.
    """
    comp = Competition(name="Aggregate Cup", type="Cup", format_engine="cup")
    db_session.add(comp)
    db_session.flush()
    tourney = Tournament(competition_id=comp.id, season_name="2025/26")
    db_session.add(tourney)
    db_session.flush()
    team_a = Team(name="Aggregate A", elo=1800)
    team_b = Team(name="Aggregate B", elo=1800)
    db_session.add_all([team_a, team_b])
    db_session.flush()

    legs = []
    if with_leg1:
        leg1 = Fixture(
            tournament_id=tourney.id,
            home_team=team_a,
            away_team=team_b,
            stage="Semi-final",
            status="Scheduled",
            leg_number=1,
            date_utc=datetime.fromisoformat("2026-02-01T20:00:00"),
        )
        legs.append((leg1, leg1_score))
    leg2 = Fixture(
        tournament_id=tourney.id,
        home_team=team_b,
        away_team=team_a,
        stage="Semi-final",
        status="Scheduled",
        leg_number=2,
        date_utc=datetime.fromisoformat("2026-02-08T20:00:00"),
    )
    legs.append((leg2, leg2_score))
    final = Fixture(
        tournament_id=tourney.id,
        home_team_placeholder="Winner SF",
        stage="Final",
        status="Scheduled",
        date_utc=datetime.fromisoformat("2026-05-01T20:00:00"),
    )
    db_session.add_all([leg for leg, _ in legs] + [final])
    db_session.flush()
    db_session.add(FixtureDependency(
        source_fixture_id=leg2.id,
        target_fixture_id=final.id,
        slot="home",
        result_type="winner",
    ))

    if leg2_penalties is not None:
        leg2.has_penalties = True
        leg2.home_penalty_score, leg2.away_penalty_score = leg2_penalties
    for leg, (home_score, away_score) in legs:
        settle_result(leg, home_score, away_score)
    db_session.commit()

    propagate_knockout_fixtures(db_session)
    db_session.commit()

    db_session.refresh(final)
    return team_a, team_b, final


def test_two_legged_tie_leg2_winner_loses_on_aggregate(db_session):
    # A wins leg 1 3-0; B wins leg 2 2-1. settle_result makes B the leg-2
    # winner, but A wins the tie 4-2 on aggregate and must advance.
    team_a, team_b, final = _settle_two_legged_semi(db_session, (3, 0), (2, 1))

    assert final.home_team_id == team_a.id


def test_two_legged_tie_leg2_winner_wins_on_aggregate(db_session):
    # A wins leg 1 1-0; B wins leg 2 3-1, so B wins the tie 3-2 on aggregate.
    team_a, team_b, final = _settle_two_legged_semi(db_session, (1, 0), (3, 1))

    assert final.home_team_id == team_b.id


def test_two_legged_tie_level_aggregate_decided_on_penalties(db_session):
    # A wins leg 1 1-0; B wins leg 2 1-0. The tie is level 1-1 on aggregate,
    # and A wins the shootout after leg 2 4-3.
    team_a, team_b, final = _settle_two_legged_semi(
        db_session, (1, 0), (1, 0), leg2_penalties=(3, 4)
    )

    assert final.home_team_id == team_a.id


def test_two_legged_tie_level_aggregate_without_shootout_does_not_advance(db_session):
    # Level 1-1 on aggregate and no shootout recorded: the tie is undecided,
    # so nobody advances and the final keeps its placeholder.
    _, _, final = _settle_two_legged_semi(db_session, (1, 0), (1, 0))

    assert final.home_team_id is None
    assert final.home_team_placeholder == "Winner SF"


def test_two_legged_tie_without_leg1_does_not_advance_leg2_winner(db_session):
    # Without leg 1 the aggregate is unknown, so B's leg-2 win is not enough.
    _, _, final = _settle_two_legged_semi(db_session, None, (2, 0), with_leg1=False)

    assert final.home_team_id is None
    assert final.home_team_placeholder == "Winner SF"


def test_nations_league_promotion_relegation(db_session):
    # Setup Nations League
    comp = Competition(name="UEFA Nations League", type="International", format_engine="nations_league")
    db_session.add(comp)
    db_session.flush()
    tourney = Tournament(competition_id=comp.id, season_name="2026/27", status="Active")
    db_session.add(tourney)
    db_session.flush()

    # Teams in League B Group 1
    teams = [
        Team(name="England", elo=1850),
        Team(name="Greece", elo=1700),
        Team(name="Ireland", elo=1600),
        Team(name="Finland", elo=1550)
    ]
    db_session.add_all(teams)
    db_session.flush()

    # Seed TournamentTeams with Division and Group
    tts = []
    for t in teams:
        tt = TournamentTeam(
            tournament_id=tourney.id,
            team_id=t.id,
            division="B",
            group_name="1"
        )
        tts.append(tt)
    db_session.add_all(tts)
    db_session.flush()

    # We also verify crud_team get_teams_by_group
    group_teams = get_teams_by_group(db_session, "B1", tournament_id=tourney.id)
    assert len(group_teams) == 4
    assert any(gt.name == "England" for gt in group_teams)

    # Let's seed completed matches so standings determine promotion/relegation
    # England wins all matches, Greece is 2nd, Ireland is 3rd, Finland loses all
    fixtures = []
    
    # England vs Finland
    fixtures.append(Fixture(
        tournament_id=tourney.id, home_team_id=teams[0].id, away_team_id=teams[3].id,
        stage="Group Stage", status="Finished", home_score=4, away_score=0, date_utc=datetime.now()
    ))
    # Finland vs England
    fixtures.append(Fixture(
        tournament_id=tourney.id, home_team_id=teams[3].id, away_team_id=teams[0].id,
        stage="Group Stage", status="Finished", home_score=0, away_score=3, date_utc=datetime.now()
    ))
    # Greece vs Ireland
    fixtures.append(Fixture(
        tournament_id=tourney.id, home_team_id=teams[1].id, away_team_id=teams[2].id,
        stage="Group Stage", status="Finished", home_score=2, away_score=1, date_utc=datetime.now()
    ))
    # Ireland vs Greece
    fixtures.append(Fixture(
        tournament_id=tourney.id, home_team_id=teams[2].id, away_team_id=teams[1].id,
        stage="Group Stage", status="Finished", home_score=1, away_score=1, date_utc=datetime.now()
    ))
    # England vs Greece
    fixtures.append(Fixture(
        tournament_id=tourney.id, home_team_id=teams[0].id, away_team_id=teams[1].id,
        stage="Group Stage", status="Finished", home_score=2, away_score=0, date_utc=datetime.now()
    ))
    # Greece vs England
    fixtures.append(Fixture(
        tournament_id=tourney.id, home_team_id=teams[1].id, away_team_id=teams[0].id,
        stage="Group Stage", status="Finished", home_score=1, away_score=2, date_utc=datetime.now()
    ))
    # England vs Ireland
    fixtures.append(Fixture(
        tournament_id=tourney.id, home_team_id=teams[0].id, away_team_id=teams[2].id,
        stage="Group Stage", status="Finished", home_score=3, away_score=1, date_utc=datetime.now()
    ))
    # Ireland vs England
    fixtures.append(Fixture(
        tournament_id=tourney.id, home_team_id=teams[2].id, away_team_id=teams[0].id,
        stage="Group Stage", status="Finished", home_score=0, away_score=1, date_utc=datetime.now()
    ))
    # Greece vs Finland
    fixtures.append(Fixture(
        tournament_id=tourney.id, home_team_id=teams[1].id, away_team_id=teams[3].id,
        stage="Group Stage", status="Finished", home_score=2, away_score=0, date_utc=datetime.now()
    ))
    # Finland vs Greece
    fixtures.append(Fixture(
        tournament_id=tourney.id, home_team_id=teams[3].id, away_team_id=teams[1].id,
        stage="Group Stage", status="Finished", home_score=0, away_score=2, date_utc=datetime.now()
    ))
    # Ireland vs Finland
    fixtures.append(Fixture(
        tournament_id=tourney.id, home_team_id=teams[2].id, away_team_id=teams[3].id,
        stage="Group Stage", status="Finished", home_score=1, away_score=0, date_utc=datetime.now()
    ))
    # Finland vs Ireland
    fixtures.append(Fixture(
        tournament_id=tourney.id, home_team_id=teams[3].id, away_team_id=teams[2].id,
        stage="Group Stage", status="Finished", home_score=1, away_score=2, date_utc=datetime.now()
    ))
    
    db_session.add_all(fixtures)
    db_session.commit()

    # Check calculate_standings
    standings = calculate_standings(db_session, "B1", tournament_id=tourney.id)
    assert len(standings) == 4
    assert standings[0]["name"] == "England"
    assert standings[3]["name"] == "Finland"

    # Evaluate promotion/relegation
    evaluate_nations_league_promotions(db_session, tourney.id)
    
    # Reload tournament teams
    db_session.expire_all()
    tt_england = db_session.query(TournamentTeam).filter(TournamentTeam.team_id == teams[0].id).first()
    tt_finland = db_session.query(TournamentTeam).filter(TournamentTeam.team_id == teams[3].id).first()
    tt_greece = db_session.query(TournamentTeam).filter(TournamentTeam.team_id == teams[1].id).first()
    
    assert tt_england.promoted == True
    assert tt_england.relegated == False
    assert tt_finland.relegated == True
    assert tt_finland.promoted == False
    assert tt_greece.promoted == False
    assert tt_greece.relegated == False
