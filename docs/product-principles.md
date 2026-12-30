# Product principles and product rules

Part 1 lists the principles we use to judge a feature or a change. Part 2 defines the product's core sets of fixtures and the rules behind them, as the code implements them today. Both come from the [GPT codebase review](codebase-review-GPT-130826.md) (sections 12 and 4.8) and issues #92 and #88.

Related documents:

- [PRODUCT.md](../PRODUCT.md): who the product is for and what it does.
- [CONTEXT.md](../CONTEXT.md): the domain glossary.
- [AGENTS.md](../AGENTS.md), section 6: the engineering rules. Rules 6, 7, 8 and 10 are also product rules, and Part 2 builds on them.
- [docs/adr/](adr/): past decisions, especially [ADR-0003](adr/0003-feed-caching-and-api-sync-strategy.md) (feed cache) and [ADR-0005](adr/0005-dynamic-watchability-ranking-and-relative-tiers.md) (tiers).

The goal behind both parts: findfootball.games is the place you open when you have limited time and want to know which match is worth watching.

## Part 1: Decision principles

The four principles in PRODUCT.md say what the product values. The seven below help you choose between two options.

### A. Recommendation first

Every major UX decision should make it easier to answer "What should I watch?".

In practice, the ranked choice comes first and supporting detail second. The homepage hero shows the best three matches today and the best two of the coming week before anything else. Deeper features such as player history (#80) or odds movement (#77) must serve that choice, not compete with it for space.

### B. Trust before convenience

Never show questionable data to avoid an empty screen.

A past match shown as upcoming does more damage than an empty column. That is why AGENTS.md rules 7, 8 and 10 exist. In practice, the Hot List says "No recommended fixtures available right now" instead of padding the list. The match inspector no longer fills gaps with invented odds or reasons; it says "No odds available" instead (#221).

### C. Explain the model

A user should understand why a match is recommended without learning the scoring formula.

In practice, a Hot List card shows the tier and the match's place in the season, for example "Must Watch · Top 3%", not the formula. The inspector lists plain reasons, such as a derby or a title decider.

### D. Progressive disclosure

Show what helps the user decide first. Show technical detail only when they ask for it.

In practice, a card shows teams, kickoff, tier and score. The four sub-scores (competitiveness, odds, form, narrative) and the reasons appear only in the inspector, which opens when the user taps a card.

### E. Dynamic over arbitrary thresholds

Prefer a relative rank to a fixed cutoff, because fixture quality changes from week to week and between competitions.

In practice, ADR-0005 replaced the fixed 75-point Hot List cutoff, because about a third of weeks had no match above it. The Hot List now uses a 65-point bar with a top-seven fallback. The homepage hero ranks matches within the day ("Best Match Today", then second and third), so a quiet day still gets a best match without inflating its tier.

### F. Personalization over feature accumulation

Favorite teams, favorite competitions and personal recommendations serve the core question better than ever-deeper analytics.

In practice, favorite-team filtering (#69) comes before player history (#80), odds movement (#77) or a wider Monte Carlo (#78). If a feature only adds analysis depth, ask whether a personalization feature would help more users pick a match.

### G. Keep the architecture boring

Prefer one authoritative data model and a plain data flow to clever filtering spread over many layers.

In practice, the database is the source of truth, the feed cache is a performance copy, and the frontend presents data (AGENTS.md rule 6). The rules for what the feed may show live in one module, `backend/services/eligibility.py`. The tier rule (#196) and the "upcoming" check (#193, #194) still exist in several places each. When a rule exists twice, delete a copy before you add a third.

## Part 2: Product rules

The Americas/Europe incident showed that "all fixtures", "good fixtures" and "Hot List fixtures" meant different things in different places. This part names each set once.

### The three sets

| Set | What it is | Where users see it |
| --- | --- | --- |
| Canonical fixture universe | Every row in the `fixtures` table (`Fixture` in `backend/database.py`): any tournament, any status, stamped or not. | Nowhere in full. Ingestion and admin tools work on it. |
| Discovery feed | The best things to watch: eligible fixtures, ranked by watchability. | Homepage (`/`) and Hot List (`/recommended`). |
| Exploration | All fixtures in a slice the user picks with filters, whatever their score. | Calendar, Standings/Groups, Bracket, team page. |

Discovery is a ranked subset of the universe. Exploration is a filtered view of it. Neither may invent fixtures, and both follow the "upcoming" rule below.

### Active tournament

A tournament is active when `Tournament.status == "Active"` (`active_tournament_ids` in `backend/services/eligibility.py`). Several are active at once, for example a league season and the Champions League. If none is active, the feed and the Hot List fall back to all tournaments (`_target_ids`).

### Stamped and unstamped fixtures

A stamp is a provider fixture id on `Fixture.api_id`. Once a tournament has at least one stamped fixture, its Scheduled unstamped rows are left out of discovery (`scheduled_unstamped_clause` in `eligibility.py`). Finished unstamped rows stay. [docs/agents/european-cup-stamping.md](agents/european-cup-stamping.md) explains why. The calendar applies the same rule (#165).

### Upcoming

The rule (AGENTS.md rule 7): a fixture is upcoming when its status is Scheduled **and** its kickoff is at or after now. Status alone is not enough. A date-only check (`matchDateStr >= todayStr`) removes past days but still lets through a Scheduled match whose kickoff passed earlier today. To pick "the next match", start from a set that still holds future fixtures (rule 8).

Live matches are in progress. The Today column shows them, but they are not upcoming. Finished matches are never upcoming. Neither are Postponed, Suspended and Cancelled ones (`STOPPED_STATUSES`): the Hot List, the featured match and the week column leave them out. The Today and Tomorrow columns, the calendar and the team page show the status in place of the kickoff time.

The code checks "upcoming" in several ways today:

| Where | Code | Check today |
| --- | --- | --- |
| Feed off-season fallback | `eligible_fixtures` in `eligibility.py` | kickoff at or after now |
| Hot List, global (served from the feed cache) | `get_recommended_fixtures` in `backend/services/queries.py` | kickoff at or after now minus 4 hours, any status but a stopped one |
| Hot List, one tournament | `recommended_fixtures` in `eligibility.py` | kickoff at or after now, any status but a stopped one; off when `TESTING=True` |
| Homepage columns | `group_enriched_fixtures` in `backend/services/enrichment.py`, `processHydratedFixtures` in `frontend/js/app.js` | not Finished or stopped, and local date on or after today |
| Team page, countries list | `get_future_fixtures_for_country` in `backend/crud/fixture.py`, `backend/routers/api_countries.py` | not Finished (countries list: nor stopped); no date check |

### Eligibility

Eligibility decides which fixtures discovery may consider. It is wider than "upcoming", because the homepage also shows recent results. `eligible_fixtures` in `backend/services/eligibility.py` returns fixtures that:

1. belong to an active tournament,
2. kick off between 14 days ago and 30 days from now, and
3. are not hidden by the unstamped rule.

If that window is empty, it returns the next 100 fixtures with a kickoff at or after now. Each surface applies the upcoming rule on top. `backend/crud/fixture.py` only wraps these functions.

### Discovery feed

`build_fixtures_feed_cache` in `backend/services/feed_builder.py` enriches the eligible fixtures and writes them to `backend/data/fixtures_feed_cache.json`. The file is a copy for speed ([ADR-0003](adr/0003-feed-caching-and-api-sync-strategy.md)); the database stays authoritative.

**Homepage.** `/api/fixtures` groups the feed in the viewer's time zone (`group_enriched_fixtures`):

- Today and Tomorrow: every match that is not Finished, in kickoff order.
- This week, the seven days after tomorrow: matches scoring 65 or more, best first, up to 8, when at least 3 qualify. Otherwise the 7 best matches of those days.
- Finished: the 30 latest results.

**Hot List.** The page is `/recommended` and the API is `/api/fixtures/recommended`. It lists upcoming fixtures scoring 65 or more, best first. If fewer than 7 qualify, it shows the 7 best upcoming fixtures instead (`select_recommended`, `RECOMMENDED_MIN_SCORE` and `RECOMMENDED_MIN_COUNT` in `eligibility.py`). The fallback draws only from upcoming fixtures.

### Tiers

A tier describes a match's quality against the whole season. A context label describes its rank within one view. [ADR-0005](adr/0005-dynamic-watchability-ranking-and-relative-tiers.md) sets out the model. The code (`get_score_tier` in `backend/scoring.py`, copied in `frontend/js/shared.js`) works from the score alone:

| Tier | Code today | ADR-0005 |
| --- | --- | --- |
| Must Watch | score 71.7 or more | top 5% of the season (72.0 or more), or top 2 of the active 8-day window |
| Recommended | score 65.0 or more | top 20% (65.0 or more), or top 5 of the active 8-day window |
| Average | score 45.0 or more | every other fixture |
| Skip | below 45.0 | not defined |

`group_enriched_fixtures` sets context labels on `/api/fixtures`: `#1 Match Today`, `#1 This Week` and `Top 3 This Week`. They do not change a tier. The homepage does not render them, and the Hot List card reads the field but its API leaves it empty. The homepage hero ranks matches in the browser instead.

### When the future set is empty

Show an empty state. Do not fill the gap with past, stale or invented matches (AGENTS.md rules 8 and 10).

- **Off-season.** If nothing falls in Today, Tomorrow or This week but later fixtures exist in the feed, the homepage shows the best 8 matches from the next match date through 8 days later. A notice says "Off-season" and gives that date. The label makes this honest.
- **Hot List.** With no upcoming fixtures, the list is empty and the page says so. ADR-0005 calls the feed "guaranteed non-empty", but that holds only while upcoming fixtures exist.
- **Feed cache.** If a rebuild finds no fixtures while active tournaments exist, the builder keeps the previous file instead of writing an empty one (AGENTS.md section 4). This guards against a failed build. It does not make old rows upcoming: the upcoming rule still applies when they are shown.

### Exploration

Exploration shows every fixture in the slice the user picked, including low scores and results.

- Calendar: `get_calendar_fixtures` in `queries.py`. One tournament, from 30 days back to 60 days ahead by default.
- Standings, Groups and Bracket: one tournament at a time.
- Team page: the team's results and future matches (`get_country_details` in `queries.py`).

The homepage region and competition filters narrow the discovery feed in the browser. They cannot reach fixtures the feed left out. Rating filters (#98) and favorite teams (#69) are still open.

Where exploration labels a match "next" or "upcoming", the upcoming rule applies. Scheduled unstamped rows should be hidden as they are in discovery. The calendar does this (#165).

## Known gaps

Places where the code does not yet follow the rules above, and the issue that fixes each one.

| Gap | Issue |
| --- | --- |
| The Hot List checks "upcoming" two ways: now minus 4 hours (cache path), or now (database path). `TESTING=True` turns the date check off. | #193 |
| The off-season fallback runs only when the 30-day window is empty. A window that holds only results skips it. | #193 |
| The homepage date check keeps a Scheduled match whose kickoff passed earlier today. | None yet. #193's today-edge tests are the closest. |
| The team page and the countries list treat any unfinished match as future, so a stale Scheduled row can show as "next match". | #194 |
| The team page and the countries list do not apply the unstamped rule. | #194 |
| The tier rule exists in several places. The homepage week (3 to qualify, then top 8, else top 7) and the Hot List (top 7) use different fallbacks. | #196, #193 |
| Must Watch starts at 71.7 in code and at 72.0 in ADR-0005 and CONTEXT.md. | #233 |
| ADR-0005's window promotion (top 2 or top 5 of the 8-day window) is not implemented. Tiers come from the score alone. | None. #196 keeps today's behaviour. |
| Context labels reach no page: the homepage ignores them and the Hot List API never sets them. | #196 (rank in every payload) |
| ADR-0003 and CONTEXT.md keep regular non-European matches off the global Hot List. `is_hot_list_eligible` in `scoring.py` computes this, but nothing reads it, so no region gate applies. | #197 |
| PRODUCT.md and README.md still describe the Hot List as 75%+. ADR-0005 retired that cutoff. | None yet. |
| CONTEXT.md defines the active season as `season_name == "2026"`. The code uses `Tournament.status == "Active"`. | None yet. |
