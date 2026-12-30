from typing import List, Optional
from pydantic import BaseModel, ConfigDict
from backend.schemas.team import TeamOut

class OddsSchema(BaseModel):
    home: float
    draw: float
    away: float

class WatchabilitySchema(BaseModel):
    overall: float
    competitiveness: Optional[float] = None
    odds: Optional[float] = None
    form: Optional[float] = None
    narrative: Optional[float] = None
    percentile: Optional[float] = None
    tier: Optional[str] = None
    context_label: Optional[str] = None

class FixtureOut(BaseModel):
    id: int
    tournament_id: Optional[int] = None
    competition_name: Optional[str] = None
    competition_badge: Optional[str] = None
    home_team: TeamOut
    away_team: TeamOut
    date: str
    formatted_time: str
    formatted_date: str
    formatted_date_short: str
    stage: str
    group_name: Optional[str] = None
    status: str
    score: Optional[str] = None
    odds: Optional[OddsSchema] = None
    watchability: WatchabilitySchema
    reasons: List[str] = []

    model_config = ConfigDict(from_attributes=True)

class FixtureScoreOut(BaseModel):
    id: int
    status: str
    score: Optional[str] = None


class GroupedFixturesResponse(BaseModel):
    today: List[FixtureOut]
    tomorrow: List[FixtureOut]
    this_week: List[FixtureOut]
    finished: List[FixtureOut]
    is_offseason: Optional[bool] = False
    offseason_notice: Optional[str] = None
    updated_at: Optional[str] = None

class CalendarTeamOut(BaseModel):
    name: str
    logo_url: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)

class CalendarFixtureOut(BaseModel):
    id: int
    home_team: CalendarTeamOut
    away_team: CalendarTeamOut
    date: str
    formatted_time: str
    formatted_date: str
    formatted_date_short: str
    stage: str
    status: str
    score: Optional[str] = None
    watchability_score: Optional[float] = None

    model_config = ConfigDict(from_attributes=True)
