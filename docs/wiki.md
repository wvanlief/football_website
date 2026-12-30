# Football Website — Expansion Wiki & Reference Guide

This wiki serves as a permanent reference point for the multi-tournament architecture and database schema design. It is updated at the completion of each implementation phase.

---

## 1. Database Schema & Architecture

The database is built on a relational SQLite model managed via SQLAlchemy, with migrations handled by Alembic. 

### 1.1 Core Models & Expansion Columns
Below are the schema updates implemented in **Phase 1: Foundation & Schema**:

#### `competitions` (Competition)
Stores the unique competition definition (persisting across seasons).
* `format_engine` (String, default: `"group_knockout"`): Defines the structural tournament engine. Allowed values: `"league"`, `"cup"`, `"group_knockout"`, `"league_phase_knockout"`, `"nations_league"`.
* `odds_api_sport_key` (String, Nullable): Maps the competition to The Odds API key (e.g. `"soccer_epl"`).
* `home_advantage_elo` (Integer, default: `0`): Configurable ELO rating boost applied to home teams (replaces legacy hardcoded `+100` ELO logic).
* `neutral_venue` (Boolean, default: `False`): Denotes whether matches in this competition are played on neutral grounds.
* `relegation_spots` (Integer, default: `0`): Number of direct relegation places.
* `promotion_spots` (Integer, default: `0`): Number of direct promotion places.
* `relegation_playoff_spots` (Integer, default: `0`): Number of promotion/relegation playoff places.

#### `teams` (Team)
Stores all team details (both club and national teams).
* `team_type` (String, default: `"National"`): Differentiates between club and national teams. Allowed values: `"Club"`, `"National"`.
* `elo_source` (String, default: `"eloratings"`): Source registry for ELO sync. Allowed values: `"clubelo"`, `"eloratings"`, `"manual"`.
* `elo_basis` (String, default: `"baseline"`): What the stored `elo` is worth. `"provider"` for a ClubElo or eloratings.net rating, `"baseline"` for a regional estimate. See "Watchability Gating & Regional Baselines" in `CONTEXT.md`.
* `api_id` (Integer, unique, Nullable): Opaque local badge-cache key (`/static/badges/{api_id}.png`), not a live API-Football team id.
* **Uniqueness**: The global unique constraint on `Team.name` is replaced with a composite unique constraint `uq_team_name_country` on `(name, country_code)` to allow name reuse across different countries/contexts.

#### `fixtures` (Fixture)
Stores match schedules, scores, and cached metrics.
* `matchday_number` (Integer, Nullable): Identifies the game week / matchday number (e.g., `1` through `38` in the Premier League).
* `api_id` (String, Nullable): External fixture API ID.
* **Uniqueness**: The global unique constraint on `Fixture.api_id` is replaced with a composite unique constraint `uq_fixture_tournament_api` on `(tournament_id, api_id)` to prevent identifier clashes between legacy World Cup IDs and prefixed Football-Data.org match ids.

#### `tournament_teams` (TournamentTeam)
Associates a team with a specific tournament edition.
* `division` (String, Nullable): Used for nested divisional brackets (e.g., `"A"`, `"B"`, `"C"`, `"D"` in the Nations League).
* `promoted` / `relegated` (Boolean): Boolean flags denoting divisional moves.
* **Standings Cache**: Standings parameters (`points`, `wins`, `draws`, `losses`, `goals_for`, and `goals_against`) are cached directly on this table to prevent expensive N+1 query calculations during standings page serving.

#### `fixture_dependencies` (FixtureDependency) — [NEW]
Models tournament bracket graphs dynamically to map knockout bracket progression.
* `source_fixture_id` (Integer, ForeignKey): Source match ID.
* `target_fixture_id` (Integer, ForeignKey): Target match ID.
* `slot` (String): Target slot for the qualified team (`"home"` or `"away"`).
* `result_type` (String): Progression driver (`"winner"` or `"loser"`).

---

## 2. Database Migrations (Alembic)

All schema changes must be versioned and migrated via Alembic.

### 2.1 Applying Migrations
To create the database or upgrade it to the latest schema, run:
```bash
python predeploy.py
```
The app never creates or changes tables. At startup it stops if a table is missing and prints a warning if a column is missing.

The `Procfile` runs the same script before the app, so a non-zero exit stops the deploy. The app, this script and Alembic all use the URL that `backend/database.py` resolves: `DATABASE_PUBLIC_URL`, then `DATABASE_URL`, then the local SQLite file. What happens depends on the database:

| Database | Action |
| :--- | :--- |
| Tracked by Alembic (production) | Upgrade to head |
| Empty | Upgrade to head |
| Not tracked, schema equal to head | Stamp head |
| Not tracked, schema equal to the first revision | Stamp that revision, then upgrade to head |
| Not tracked, any other schema | Stop, list the differences, change nothing |

The comparison covers tables, columns, column type families, nullability, primary keys, unique rules and foreign keys. It ignores server defaults, index and constraint names, and non-unique indexes.

On PostgreSQL the script holds an advisory lock, so two containers that start together migrate one after the other. A container that waits longer than `PREDEPLOY_LOCK_TIMEOUT` seconds (default 120) fails.

### 2.2 SQLite Batch Migration Notice
Due to SQLite's structural constraints (lack of direct support for `ALTER COLUMN`, dropping indexes, or adding constraints on existing tables), all migration revisions modifying constraints or column nullability must use Alembic's `batch_alter_table` context:
```python
with op.batch_alter_table('teams', schema=None) as batch_op:
    batch_op.drop_index('ix_teams_name')
    batch_op.create_index('ix_teams_name', ['name'], unique=False)
```
Do not apply plain `op.alter_column` or `op.drop_constraint` statements to SQLite tables directly. `python -m alembic revision --autogenerate` drafts migrations in this form.

### 2.3 Downgrades
Restore a backup rather than downgrade production. Two downgrades restore rules that newer data can break, so they count the offending rows and refuse before changing anything:
* `4375071e371a` refuses while a fixture has no home or away team.
* `4bb60ab74106` refuses while two teams share a name, or two fixtures share an `api_id`.

A command that goes back several revisions is a single transaction on PostgreSQL, so a refusal undoes all of it. On SQLite the revisions before the refusal stay downgraded.

---

## 3. Seeding & Data Ingestion Workflows

Seeding new league/cup structures is a three-step command-line process.

### Step 3.1: Seed Teams & Squad Spotlight Players
To fetch and seed teams (e.g. Premier League, league=39, season=2026):
```bash
python -m backend.ingestor fetch-teams --league=39 --season=2026
```
This fetches teams from Football-Data.org (then openfootball), inserts them as `"Club"` entities, and stores crests without the API-Sports CDN. Squad spotlight ingestion from API-Football is retired.

### Step 3.2: Verify and Import ELO Mappings (ClubElo)
`fetch_clubelo_ratings` tries these sources in order. A later source only adds clubs, never replaces a rating:

1. The CSV API, `http://api.clubelo.com/<date>`.
2. `https://clubelo.com/Ranking`, when the CSV is missing or thin (no Bayern, or fewer than 500 clubs). A club also gets its rating under its approved CSV name, taken from the club's link on the page.
3. The approved rows of `elo_name_review.json`, when both are thin. These are last known ratings, not live ones: they rate new clubs at seeding, and never replace a rating already stored.

Each fetch logs how many names came from each source, and the date of the ranking page.

Since ClubElo uses distinct team spellings, ELO integration uses a fuzzy-matched verification flow.

1. **Generate review file**:
   ```bash
   python -m backend.ingestor review-elo-matches
   ```
   Generates a JSON review list at `backend/data/elo_name_review.json` fuzzy matching DB clubs against ClubElo. Match confidences below `0.85` are marked `"needs_review"`.
   
2. **Review and approve**:
   Open `elo_name_review.json` and change the `"status"` of correct matches to `"approved"`. Correct any club name mismatches manually (e.g. mapping `"Nottingham Forest"` to `"Forest"`).
   Add `"reviewed_by"` to every row you decide on, approved or left at `"needs_review"`. Re-running `review-elo-matches` keeps those rows as written, and a test fails on any approval below `0.85` without the marker or any ClubElo name approved for two teams.
   `clubelo_name` may be the name shown on the Ranking page, which cuts names at 16 characters, or the club's link there (`Fortaleza CE` for `/fortaleza-ce`). Use the link when two clubs share a shown name.
   A club without a row is looked up by its own name. When ClubElo gives that name to another club, map the right one, or leave the row at `"needs_review"` with the same name and `"reviewed_by"`: the sync then skips the club (`Portuguesa`).
   
3. **Commit approved mappings**:
   ```bash
   python -m backend.ingestor apply-elo-matches --file=backend/data/elo_name_review.json
   ```
   Writes ELOs and logs `EloHistory` in the database for approved entries.

### Step 3.3: Seed Fixtures & Matchdays
Once teams and ELOs are loaded, fixtures can be seeded (idempotently):
```bash
python -m backend.ingestor seed-competition --league=39 --season=2026 --comp-name="Premier League" --comp-type="League" --format-engine="league"
```
This creates the tournament edition, loads game weeks, and calculates default ELO-weighted odds (incorporating ELO home advantages if `neutral_venue=False`). Running this multiple times updates existing fixture results and statuses without duplicate inserts.

### 3.4 Target Remote Database Execution
By default, the local environment uses a local SQLite database (`sqlite:///./football_games.db`) to ensure maximum speed and latency-free local development. 

To run seeding, migrations, or database updates against the remote database (such as the production Postgres instance on Railway), the user should execute the commands themselves by providing the `DATABASE_URL` connection string prefix or setting it in the shell environment. For example:

```bash
# Run database migrations on remote database
DATABASE_URL=postgresql://your-username:your-password@your-railway-host:port/railway python -m alembic upgrade head

# Run seeding on remote database
DATABASE_URL=postgresql://your-username:your-password@your-railway-host:port/railway python -m backend.ingestor seed-competition --league=39 --season=2026 --comp-name="Premier League" --comp-type="League" --format-engine="league" --odds-key="soccer_epl" --home-advantage=70
```

> [!WARNING]
> Do not persist the remote `DATABASE_URL` inside the local `.env` file during development as it causes remote queries to run very slowly. Always execute remote commands on demand.


---

## 4. Smart Background Updater & Live Scoring Engine

The background updates are managed by [updater.py](file:///c:/Users/user/PycharmProjects/football_website/backend/services/updater.py), which is designed to run periodically (e.g. via cron jobs calling the `/api/admin/update` and `/api/admin/update-live` API endpoints).

### 4.1 Update Tasks Overview
1. **Full Update** (`python -m backend.services.updater`):
   * Runs less frequently (e.g., hourly or twice daily).
   * Updates yesterday and today via one Football-Data.org matches query (`GET /v4/matches?dateFrom=&dateTo=`).
   * Other competitions use one API-Football call per date. Highlightly is asked once per date (all pages, up to 3 x 100 matches) for those API-Football lacks.
   * Fetches latest betting odds using The Odds API.
   * Synchronizes team ELO ratings, and gives teams that no provider rates their regional baseline.
2. **Live Score Update** (`python -m backend.services.updater --live`):
   * Runs frequently (e.g., every 2 minutes) during active match windows.
   * **Active Match-Window Gating**: Scans the database for fixtures scheduled to start in the next 15 minutes or that started within the last 3 hours. If none are found, it exits immediately without making external API requests.
   * Updates scores and match statuses in real-time.
   * Asks **Highlightly** once per distinct UTC kickoff date, for all competitions together. Rows are matched on league name, country, team names and kickoff.
   * One **API-Football** `live=all` call covers competitions Highlightly has no row for, and all of them when the request fails or a page is missing.
   * If a match concludes, it calculates the ELO change, logs ELO history, and updates team streaks and forms.

### 4.2 Credentials Configuration
Make sure the following variables are defined in the environment or local `.env` file:
```env
THE_ODDS_API_KEY=your_odds_api_key
FOOTBALL_DATA_ORG_KEY=your_football_data_org_key
```

### 4.3 ELO Gating Optimization
To prevent unnecessary external HTTP requests:
* **Club ELO Sync (ClubElo)**: Runs in every daily update, whatever the results sync returned (`elo.sync_club_ratings`). Automatically gated to execute at most once per UTC day by checking the latest `EloHistory` records. A failed fetch writes none, so the next run tries again, and it never undoes stored results. Regional baselines are never written there, so they cannot block that sync.
* **National ELO Sync (eloratings.net)**: Runs in every daily update as well (`elo.sync_national_ratings`), with the same once-per-UTC-day gate on national teams, and only while an international competition has an active tournament.

---

## 5. Production Smoke Tests

`.github/workflows/smoke-tests.yml` checks the live site after each successful production deploy, every day at 06:37 UTC, and by hand. It runs `backend/scripts/smoke_check.py`, which only sends GET requests and needs no token:

* `/`, `/bracket`, `/calendar` and `/recommended` return 200.
* `/api/fixtures`, `/api/fixtures/recommended`, `/api/fixtures/calendar` and `/api/competitions` return 200 and valid JSON.
* The feed embedded in `/` is not empty while a tournament is active.
* No match in the Today, Tomorrow and This week lists or in the recommended list is still Scheduled more than 4 hours after kickoff. The feed in `/` is left out: it also holds the last 14 days, where a postponed match stays Scheduled.

Failing checks are retried for 3 minutes, because a deploy may still be starting.

### 5.1 Run It Locally
```bash
python backend/scripts/smoke_check.py                         # production
python backend/scripts/smoke_check.py http://localhost:8000   # a local server
```

### 5.2 The Alert
A failing run opens the issue "Production smoke test failing", assigned to the repository owner, or comments on it if it is already open. The next passing run closes it. `backend/scripts/alert_issue.py` does this. Another scheduled check can call it with its own title.

To test the alert, open **Actions > smoke tests > Run workflow** on GitHub:
1. Enter `https://findfootball.games/wrong` as the site to check. After about 3 minutes the run fails and the issue opens.
2. Run it again with the field empty. When all checks pass, the issue closes.

GitHub disables a workflow that has a schedule after 60 days without repository activity. Turn it back on from the same page.
