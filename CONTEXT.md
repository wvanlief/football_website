# Domain Glossary & Model Conventions (findfootball.games)

## Team Badges & Assets
- **`logo_url`**: Canonical URL string stored on the `Team` model pointing to the team's crest image (`/static/badges/{api_id}.png` for clubs, a Football-Data.org crest URL, an API-Sports media CDN URL, or flagcdn for national teams).
- **`badge_url`**: Resolved crest URL on `Team` for API payloads. Prefers a stored HTTP `logo_url`, then rewrites local `/static/badges/{api_id}.png` to `https://media.api-sports.io/football/teams/{api_id}.png`, then flagcdn. `api_id` is an opaque local cache key, not a live fixture-provider team id. Serving club crests from `media.api-sports.io` is allowed; that host is not used as a fixture API.
- **Badge Caching**: Club badges already on disk under static assets are served from `/static/badges/{api_id}.png` and rewritten to the API-Sports media CDN in API payloads and `getFlagUrl`. New clubs can store a Football-Data.org crest on `logo_url`. National flags use flagcdn.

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
- **Priority Fallback Chain**: Season fixture ingestion tries `Football-Data.org` → `openfootball` → `Football-API` (for competitions outside Football-Data.org's map) → `TheSportsDB` per competition when a source fails, returns no fixtures, or lacks a mapping. The daily date overlay uses Football-API for competitions outside Football-Data.org coverage and Highlightly for active competitions missing from that date's Football-API response or when the response fails or is empty. Odds remain on The Odds API; live scores come from Highlightly, then API-Football.
- **TheSportsDB coverage**: Last-resort season source for cups the earlier providers miss on the free plan or published datasets — notably **UEFA Europa League** and **UEFA Conference League**.
- **Opaque identifiers**: `Team.api_id` is a denormalized local badge-cache key (`/static/badges/{api_id}.png`), not a live API-Football team id. `Competition.api_league_id` is an opaque catalog identifier (UCL remains `2` for admin seed).
- **Stamp**: Overlay writes a provider fixture id onto `Fixture.api_id` (`fd_…` from Football-Data.org, `of_…` from openfootball, `tsdb_…` from TheSportsDB, `fa_…` from Football-API, or `hl_…` from Highlightly). That is the stamp. Unstamped means `api_id` is null or blank — a local seed/draw row not linked to a provider event. Unstamped is not “unplayed”, and leftover SELECT results are not a delete list. See `docs/agents/european-cup-stamping.md`.

## Global API Sync & Quota Management
- **Single-Call Daily Sync**: Yesterday and today’s scores update via one Football-Data.org matches query (`GET /v4/matches?dateFrom=YESTERDAY&dateTo=TODAY`). The daily fixture overlay also makes one Football-API `/fixtures?date=` call for each date, then queries Highlightly once for the whole date (up to 3 pages of 100 matches) when competitions are absent from that response or it fails or is empty. Only rows of those competitions are applied. If a page is missing, those without a row are asked for by league name.
- **Live Score Polling**: 15-minute polling during active match windows asks Highlightly once per distinct UTC kickoff date, whatever the number of competitions. One API-Football `/fixtures?live=all` call covers competitions with no row, and all of them when the request fails or a page is missing.
- **Same-name leagues**: A Highlightly row is matched on league name and country (`COMPETITION_COUNTRIES` in `providers/highlightly.py`), then on team names and kickoff. A "Premier League" row from another country is ignored; a row without a country is accepted. Leagues that Highlightly names differently are in `LEAGUE_NAMES`. In a seeded league its rows only settle results, and never add clubs or matches.

## Watchability Gating & Regional Baselines
- **Daily ratings**: The daily update asks ClubElo (`elo.sync_club_ratings`) and eloratings.net (`elo.sync_national_ratings`) once per UTC day each, also on days with results. It asks eloratings.net only while an international competition is active. The tournament adapters sync no ratings.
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
