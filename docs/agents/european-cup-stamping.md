# European-cup stamping

How leftover Champions League, Europa League, and Conference League rows relate to overlay, the homepage feed, and human SQL review. Read this before deleting production fixtures, “fixing” duplicate UCL rows, or assuming unstamped means fake.

Tracker: leftover review is #145 (human SQL only). Follow-ups from the 2026-09-17 production pass are #165.

## Stamp

A **stamp** is a provider fixture id on `fixtures.api_id`.

- Football-Data.org: `fd_575331`
- openfootball: `of_…`
- Football-API: `fa_…`
- Highlightly: `hl_…`
- TheSportsDB: `tsdb_…`

A provider replaces another's stamp only if it ranks higher (see Stamp priority in `CONTEXT.md`), so an `fd_` stamp stays `fd_` whichever overlay runs next.

Overlay is additive (#142): match an existing row by provider id, then unique home/away in that tournament, then kickoff window; on match, stamp (if the priority allows) and update date/stage; on no match, INSERT. It must not DELETE and must not change home or away. A knockout rematch of a league-phase pairing is a new row (#216): a lone League Phase, Group Stage or Regular Season row matches a match in another stage only inside the ±12h kickoff window.

The home/away lookup compares team **ids**, so the provider's teams must resolve to the same clubs as the existing row. A provider team resolves through its external-id mapping first, then by name. `seed_competition` (seed-one) and both overlay methods run `merge_club_aliases` before they resolve teams, so a mapping onto a known alias duplicate is folded into the catalog club first (#165).

**Unstamped** means `api_id` is null or blank (`is_stamped` and `unstamped_clause` in `backend/services/ingestion/fixture_identity.py`). The row is a local seed/draw leftover until overlay links it. Unstamped is not “unplayed”: Liverpool vs Atlético Madrid on 2026-09-09 is Finished and stamped (`fd_575331`).

## Leftover SELECT (#145)

Scheduled, unstamped, 2026/27 European cups, and no stamped twin with the **same** `tournament_id` + `home_team_id` + `away_team_id`. That result is not a delete list.

- Official pairing still in the result (example: Liverpool vs Atlético, or Barcelona vs Aston Villa with no `fd_…` row) → overlay missed it, or stamped a copy on a duplicate club (see “Why overlay inserted beside draw rows”) → leave the row.
- Invented knockout placeholders (Play-offs through Final before those rounds exist in the provider) → human may delete.
- Unstamped row whose stamped twin already exists with the same team ids → overlay inserted beside the draw row; the unstamped id is the leftover.

There is no purge job for European leftovers. Human SQL review (#145) is the only path that may remove a row. Overlay stays additive. Cascaded fixture odds go with a deleted fixture. Do not delete teams.

## Production snapshot (2026-09-17)

Query production via gitignored `.env.local/secrets` (`DATABASE_PUBLIC_URL` or a raw URL). Do not put `DATABASE_PUBLIC_URL` in `.env`: `backend/database.py` prefers it over SQLite, so local uvicorn would hit Postgres.

| Competition | Stamped | Unstamped | Leftover SELECT |
| --- | ---: | ---: | ---: |
| UEFA Champions League | 192 | 140 | 106 |
| UEFA Europa League | 44 | 189 | 189 |
| UEFA Conference League | 158 | 153 | 153 |

Leftover SELECT total **448**. Knockout placeholders (Play-offs through Final) are invented. League-phase leftovers mix official unstamped pairings with the old draw calendar. Europa’s 144 leftover league-phase rows are the full local EL calendar; overlay only stamped 44 other rows.

Known official 2026-11-03 UCL slots:

| Unstamped id | Pairing | Stamped twin (same team ids) |
| --- | --- | --- |
| 12074 | Shakhtar Donetsk vs Sporting CP | 12193 `fd_575377` |
| 12076 | Atlético Madrid vs Bayern München | 12196 `fd_575381` |
| 12081 | Manchester United vs Roma | 12198 `fd_575383` |
| 12077 | Barcelona vs Aston Villa | none |
| 12082 | Villarreal vs Paris Saint Germain | none |

## Why overlay inserted beside draw rows (#165)

Reconstructed from code history and a local replica copy; not yet checked against production rows.

Football-Data.org seeding before 2026-09-11 resolved teams by short name with exact matching. It created duplicate clubs (`Shakhtar`, `Barça`, `PSG`, `Bayern`, `Man United`, `Atleti`, `Roma`) and mapped the Football-Data team ids onto them. The overlay behind the snapshot resolved teams through those mappings. Its home/away lookup therefore missed the draw row, which uses the catalog club, and it inserted. `merge_club_aliases` ran only **after** that upsert:

- `Shakhtar`, `Bayern` and `Man United` had aliases (added 2026-09-11), so the merge moved the inserted row onto the catalog club. That produced the same-team-ids twins (12074 beside 12193).
- `Barça` had no alias until 2026-09-25, and `PSG` had none until #259, so those inserted rows kept the duplicate club. The leftover SELECT reports “none”, but the stamped copy may still be on the homepage under the duplicate's name. Any seed since 2026-09-25 folds `Barça` into `Barcelona`, so 12077 should now have a same-team-ids twin.

`Paris Saint-Germain FC` also missed `Paris Saint Germain` on name lookup, because the lookup key kept the hyphen. Since #165 the key reads a hyphen as a space. A Football-Data mapping that already points at a duplicate PSG club still wins. Folding that club into `Paris Saint Germain` deletes the duplicate team row, so it is a human decision, like a #145 delete: see the next section.

## Duplicate clubs and doubled matches (#259)

A club stored under two names has its matches stored twice. `backend/data/team_merge_review.json` lists the reviewed pairs and the matches that name the wrong club. Only `approved` entries are acted on.

```
python -m backend.cli merge-duplicate-teams            # report, changes nothing
python -m backend.cli merge-duplicate-teams --execute  # one transaction per entry
python -m backend.cli recalculate                      # tables, streaks, model odds, unplayed scores, feed
```

- An entry is refused when a name is missing or used twice, the clubs played each other, or two finished copies of a match disagree. The rest still runs, and the command exits 1.
- The kept match takes the other copy's result, bookmaker odds, player stats and bracket links. A named round replaces "League Phase", because some providers gave every match that label (#188).
- Each approved pair is also in `TEAM_NAME_ALIASES`. Seeds and overlays apply those aliases, but skip a pair whose merge would delete a match.
- To approve a new suspect, add it to the review file and to `TEAM_NAME_ALIASES`. A test keeps them in step.

Read-only check before acting (any day, any cup):

```sql
SELECT f.id, f.api_id, f.stage, f.date_utc, th.id, th.name, ta.id, ta.name
FROM fixtures f
JOIN tournaments t ON t.id = f.tournament_id
JOIN competitions c ON c.id = t.competition_id
JOIN teams th ON th.id = f.home_team_id
JOIN teams ta ON ta.id = f.away_team_id
WHERE c.name = 'UEFA Champions League' AND t.season_name = '2026/27'
  AND f.date_utc >= '2026-11-03' AND f.date_utc < '2026-11-04'
ORDER BY f.date_utc, f.id;
```

## What the app shows

Once a tournament has **any** stamp, `scheduled_unstamped_clause` in `backend/services/eligibility.py` omits **scheduled unstamped** rows in that tournament. Homepage feed, tournament fixture lists, recommended and the calendar (`get_calendar_fixtures` in `backend/services/queries.py`, since #165) use that clause. All three 2026/27 European cups already have stamps, so the 448 leftovers are hidden on those surfaces.

Stamped copies are what the visitor sees (Shakhtar vs Sporting as 12193, not 12074).

Official unstamped rows with **no** same-team-ids twin are hidden too. Barcelona vs Aston Villa (12077) is hidden; a stamped copy on a duplicate club, if there is one, is shown under that club's name.

Finished unstamped rows stay eligible. The 448 leftovers are all Scheduled.

## Agent rules

1. Re-count before acting; the snapshot above ages.
2. Human SQL only for DELETE. Do not add a purge job to seeder, updater, or overlay.
3. Do not mass-delete the leftover SELECT.
4. Prefer stamping the existing row over inserting a second official pairing. Merge alias duplicates before resolving provider teams.
5. After overlay, confirm a known official pairing is stamped (Liverpool vs Atlético 2026-09-09) and that a leftover invented pairing is hidden on the homepage.
