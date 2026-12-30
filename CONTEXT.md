# Domain Glossary & Model Conventions (findfootball.games)

## Team Badges & Assets
- **`logo_url`** (column on `Team`): Crest URL that a provider supplied, such as a Football-Data.org crest. Older clubs still hold a `/static/badges/{api_id}.png` path from a removed badge download; those files are not deployed.
- **`badge_url`**: The one rule that picks a team's crest; API payloads send it under the key `logo_url`. It prefers a stored HTTP `logo_url`. A club without one gets `https://media.api-sports.io/football/teams/{id}.png`, where the id is its `football_api` row in `external_team_mappings`, else `Team.api_id`. No other provider's id is used. Then flagcdn for national teams with a two-letter country code, then the default badge. Serving club crests from `media.api-sports.io` is allowed; that host is not used as a fixture API.
- **Crests in the browser**: `getFlagUrl` shows the URL the API sent and never builds one from an id. When the API sends the default badge, a national team gets its flagcdn flag by name.

## Season & Date Filtering
- **Date Anchoring**: Fixture recommendations and hot lists must filter strictly against `datetime.now(target_tz)` for active/upcoming matches, anchored to current or upcoming matchdays.
- **Active Season Filtering**: Only query fixtures for active current seasons (`season_name == "2026"`) to prevent past resolved seasons (e.g. 2025) from polluting the hot list.

## Competition Format & UI Routing
- **`format_engine`**: Determines UI rendering layout and the header label for the table view (one HTML page: `group.html`):
  - `league`: Header says **Standings** (`/group/standings`). Single table. Bracket tab hidden.
  - `league_phase_knockout`: Header says **Standings** (`/group/standings`). Single 36-team table (Top 8 auto-R16, 9-24 playoff, 25-36 eliminated). Bracket enabled for knockout.
  - `cup`: Header hides the table link. Pure knockout on **Bracket**.
  - `group_knockout` / `nations_league`: Header says **Groups** (`/group/A`). Group tables + knockout on **Bracket**.
- Public surfaces and routes: `docs/site-map.md`.

## Performance & Pre-Calculated Feed Caching
- **Pre-Calculated Feed JSON**: The homepage, `/api/fixtures` and `/api/fixtures/recommended` read from a pre-built JSON document (`fixtures_feed_cache.json`), rebuilt by the updater. It is the only cache of fixtures. A request scans the database only when the file is missing (one build, shared by concurrent requests) or when it passes a `tournament_id`.
- **Twice-Weekly Heavy Enrichment**: Heavy fixture enrichment (narrative scoring, ELO calculations, competitiveness) runs twice a week (Monday/Friday). Score updates read existing pre-computed fields.

## Multi-Source Fixture Ingestion
- **Priority Fallback Chain**: Season fixture ingestion tries `Football-Data.org` → `openfootball` → `Football-API` (for competitions outside Football-Data.org's map) → `Highlightly` (same competitions) → `TheSportsDB` per competition when a source fails, returns no fixtures, or lacks a mapping. The daily date overlay uses Football-API for competitions outside Football-Data.org coverage and Highlightly for active competitions missing from that date's Football-API response or when the response fails or is empty. Odds remain on The Odds API; live scores come from Highlightly, then API-Football.
- **Normalized match**: The one shape every provider returns, `NormalizedMatch` in `backend/services/ingestion/normalized_match.py`: stamp, kickoff in UTC, both clubs as the provider names them, status, stage, matchday, score, penalties and leg. Each provider translates its own codes in its own module. A code its table lacks is logged once and leaves the status Scheduled and the stage unset. A match without a readable kickoff is refused. Providers write nothing: `FixtureUpserter` resolves the clubs and stores the match, and `record_match` in `lifecycle.py` writes kickoff, status and score.
- **Fixture status**: `Scheduled`, `Live`, `Finished`, or one of `STOPPED_STATUSES`: `Postponed`, `Suspended`, `Cancelled`. A stopped match has no result, is never upcoming, and goes back to Scheduled when a provider gives it a new date. A Finished match changes only through another Finished report. An awarded match is Finished with the score the provider gives.
- **Fixture stage**: `Group Stage`, `Regular Season` and `League Phase` are the table stages, and only their matches have a matchday. The others are `Preliminary Round`, `Qualifying`, `1st Qualifying Round` and so on, `Play-offs`, `1st Round` and so on, `Round of 512` to `Round of 16`, `Quarter-final`, `Semi-final`, `3rd Place` and `Final`. `Knockout Round` is a cup match whose round no provider names. Older rows keep other spellings ("Quarter-finals", "Group Stage - 3") until a provider reports them again; read those with `read_round`.
- **Legs**: `number_legs` in `knockout.py` sets `leg_number` after each batch: two matches of the same clubs in the same knockout stage, with the venues swapped, are leg 1 and leg 2. An FA Cup replay is numbered the same way.
- **TheSportsDB coverage**: Last-resort season source for cups the earlier providers miss on the free plan or published datasets — notably **UEFA Europa League** and **UEFA Conference League**.
- **What a seed owns**: On an existing competition a seed updates only `api_league_id` and `odds_api_sport_key`, and only when it has a value. It sets a tournament's status only when it creates the tournament, which also completes the older seasons if the provider returned fixtures. It fetches and runs the pre-flight check before it writes, so an aborted seed changes nothing. Seeding never deletes a fixture, odds row or rating history; an alias merge may remove a duplicate club.
- **Season window**: Seeds and overlays refuse and log a fixture that kicks off outside its tournament's season (`backend/services/ingestion/season.py`). "2026/27" runs from 15 June to 30 June, "2026" is the calendar year, and any other format accepts every date.
- **Opaque identifiers**: `Team.api_id` is the API-Football club id that the removed API-Football client stored. It is used for crests and never sent to a fixture provider; `TeamResolver` drops an id from any other provider. `Competition.api_league_id` is an opaque catalog identifier (UCL remains `2` for admin seed).
- **Stamp**: Overlay writes a provider fixture id onto `Fixture.api_id` (`fd_…` from Football-Data.org, `of_…` from openfootball, `tsdb_…` from TheSportsDB, `fa_…` from Football-API, or `hl_…` from Highlightly). That is the stamp. Unstamped means `api_id` is null or blank — a local seed/draw row not linked to a provider event. Unstamped is not “unplayed”, and leftover SELECT results are not a delete list. See `docs/agents/european-cup-stamping.md`.
- **Stamp priority**: `fd_` > `of_` > `fa_` > `hl_` > `tsdb_` > ids without a known prefix. This is the fallback chain order, declared as `STAMP_PRIORITY` in `backend/services/ingestion/fixture_identity.py`. An overlay replaces a stamp only with one of the same provider or a higher one. A lower provider still matches the row and updates its date, stage and score. Bare numbers (`1377864`) are API-Football ids stored before stamps had prefixes. They count as stamped, and any provider may replace them.

## Global API Sync & Quota Management
- **Single-Call Daily Sync**: Yesterday and today’s scores update via one Football-Data.org matches query (`GET /v4/matches?dateFrom=YESTERDAY&dateTo=TODAY`). The daily fixture overlay also makes one Football-API `/fixtures?date=` call for each date, then queries Highlightly once for the whole date (up to 3 pages of 100 matches) when competitions are absent from that response or it fails or is empty. Only rows of those competitions are applied. If a page is missing, those without a row are asked for by league name.
- **Live Score Polling**: 15-minute polling during active match windows asks Highlightly once per distinct UTC kickoff date, whatever the number of competitions. One API-Football `/fixtures?live=all` call covers competitions with no row, and all of them when the request fails or a page is missing.
- **Same-name leagues**: A Highlightly row is matched on league name and country (`COMPETITION_COUNTRIES` in `ingestion/club_country.py`), then on team names and kickoff. A "Premier League" row from another country is ignored; a row without a country is accepted. Leagues that Highlightly names differently are in `LEAGUE_NAMES`. In a seeded league its rows only settle results, and never add clubs or matches.
- **Same-name clubs**: `TeamResolver` matches a new provider id on the club's name and on where it plays: the countries and confederations of its competitions, or its country code when that is a real one. A stored club that plays elsewhere is another club, so a new club is created and linked. When several clubs still fit, the match is skipped and logged (`Team matching:`), and no id is linked.

## Watchability Gating & Regional Baselines
- **`elo_basis`**: Where `Team.elo` comes from. `provider` means ClubElo or eloratings.net rates the team, and we never alter that number. `baseline` means no provider does, and the number is a regional estimate. 1500 is a valid rating, so code reads `elo_basis` and never compares the number to decide whether a team is rated. `elo_source` is something else: which provider to ask.
- **Regional ELO Baselines**: 1620 for South America, 1520 for North America, 1500 elsewhere (`backend/services/ratings.py`). A club takes the region of the competitions it plays most matches in, because club country codes are often wrong (#227); the code decides only for national teams and clubs without matches. The value is stored on the team, so scoring, odds, the simulation and the API read the same number. The daily update and every seed refresh it (`elo.refresh_baselines`).
- **What an estimate may not do**: Two `baseline` teams are capped at 40 for ELO proximity and score the neutral 50 for odds unless a bookmaker prices the match. Reasons that compare ratings, or model prices made from them, need two `provider` teams. The interface shows an estimate as `~1620 est.`.
- **No ratings computed from results**: a backtest on the August 2026 data found no reliable gain over the baselines (#32). Run `python -m backend.scripts.backtest_elo` again when more results are stored.
- **Non-European Watchability Gating**: Regular non-European matches are suppressed from the global Hot List unless tagged as **Major Derbies**, late-stage knockouts, or filtered via the **Americas** region tab.

## Dynamic Watchability Ranking & Tiers
- **Intrinsic Watchability Score**: The underlying numerical score (0-100) computed from ELO, betting odds, form, and narrative. Treated as a ranking metric rather than a primary user-facing label.
- **Global Percentile**: Percentile rank representing intrinsic match quality relative to the full season distribution (p80 = Top 20% / ~65.4, p95 = Top 5% / ~71.7, p99 = Top 1% / ~80.1).
- **Contextual View Rank**: Relative position computed within a specific display horizon (e.g., `#1 Match Today` in the daily bucket; `Top 3 this Week` in weekly views).
- **Recommendation Tiers**:
  - `Must Watch`: Global Top 5% (score $\ge 72$) or Top 2 matches in active 8-day window.
  - `Recommended`: Global Top 20% (score $\ge 65$) or Top 5 matches in active 8-day window.
  - `Average`: Standard fixtures outside top percentiles.
  - `Recommended Feed Fallback`: If fewer than 7 matches qualify in the active upcoming window, fallback to the Top 7 highest-rated upcoming matches.
  - `_Avoid_`: Fixed score cutoffs (e.g. `>= 75.0`), hardcoded static gem thresholds.
