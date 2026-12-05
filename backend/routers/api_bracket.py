from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from backend.database import Tournament, get_db
from backend.routers.api_admin import verify_admin_token
from backend.schemas.tournament import CombinedBracketResponse
from backend.services.simulation import get_probabilities, run_monte_carlo_simulation, get_tournament_bracket_tree

router = APIRouter(prefix="/api/bracket", tags=["Bracket"])

MONTE_CARLO_ENGINE = "group_knockout"


def _resolve_tournament(db: Session, tournament_id: Optional[int]) -> Tournament:
    """Return the requested tournament, or the first active one when no id is given.

    Raises 404 when there is none, so nothing downstream runs or writes for it.
    """
    if tournament_id is None:
        tourney = db.query(Tournament).filter(Tournament.status == "Active").first()
    else:
        tourney = db.query(Tournament).filter(Tournament.id == tournament_id).first()
    if tourney is None:
        detail = "No active tournament." if tournament_id is None else "Tournament not found."
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)
    return tourney


def _format_engine(tourney: Tournament) -> str:
    if tourney.competition and tourney.competition.format_engine:
        return tourney.competition.format_engine
    return MONTE_CARLO_ENGINE


@router.get("", response_model=CombinedBracketResponse)
def get_bracket(
    tournament_id: int = Query(None, description="Filter by tournament ID"),
    db: Session = Depends(get_db)
):
    """
    Returns bracket data for the selected tournament. Never starts a simulation.
    Group+knockout tournaments serve their stored Monte Carlo results; without them,
    and for every other engine, the bracket comes from stored knockout fixtures
    with no probabilities.
    """
    tourney = _resolve_tournament(db, tournament_id)
    if _format_engine(tourney) == MONTE_CARLO_ENGINE:
        stored = get_probabilities(tourney.id)
        if stored:
            return stored
    return get_tournament_bracket_tree(db, tournament_id=tourney.id)


@router.post(
    "/simulate",
    response_model=CombinedBracketResponse,
    dependencies=[Depends(verify_admin_token)],
)
def trigger_simulation(
    tournament_id: int = Query(None, description="Filter by tournament ID"),
    db: Session = Depends(get_db)
):
    """
    Admin only. Runs a fresh Monte Carlo simulation for a group+knockout tournament
    and replaces the stored results the bracket page and narrative scoring read.
    """
    tourney = _resolve_tournament(db, tournament_id)
    if _format_engine(tourney) != MONTE_CARLO_ENGINE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Monte Carlo simulation only runs for {MONTE_CARLO_ENGINE} tournaments.",
        )
    return run_monte_carlo_simulation(db, tournament_id=tourney.id)
