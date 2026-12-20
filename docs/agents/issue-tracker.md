# Issue tracker: GitHub

Issues and PRDs for this repo live as GitHub issues. Use the `gh` CLI for all operations.

## Conventions

- **Create an issue**: `gh issue create --title "..." --body "..."`. Use a heredoc for multi-line bodies.
- **Read an issue**: `gh issue view <number> --comments`, filtering comments by `jq` and also fetching labels.
- **List issues**: `gh issue list --state open --json number,title,body,labels,comments --jq '[.[] | {number, title, body, labels: [.labels[].name], comments: [.comments[].body]}]'` with appropriate `--label` and `--state` filters.
- **Comment on an issue**: `gh issue comment <number> --body "..."`
- **Apply / remove labels**: `gh issue edit <number> --add-label "..."` / `--remove-label "..."`
- **Close**: `gh issue close <number> --comment "..."`

Infer the repo from `git remote -v` — `gh` does this automatically when run inside a clone.

## Project board

Open issues live on the GitHub project **findfootballgamesProject** (owner `wvanlief`, project number `1`). The board holds real issues only: never add draft cards.

### Fields

Every open issue on the board has these four fields set:

| Field | Values | Meaning |
|---|---|---|
| **Theme** | Delivery & tests · Security & privacy · Database & migrations · Ingestion & providers · Season data ops · Competition logic · Ranking & watchability · Frontend & UX · Product & features | The area the work belongs to. |
| **Phase** | 0 Stop the bleeding · 1 Safety net · 2 Ingestion core · 3 Read paths & ranking · 4 Competition logic · 5 Frontend & UX · 6 Features · 7 Parked | The order to work in, not a date. Inside a phase, native blocked-by links decide what goes first. |
| **Readiness** | 💡 Idea · 📐 Shaped · 🔧 Impl-Ready | Same scale as `docs/project_triage_matrix.md`. Idea: concept only, needs design. Shaped: problem and direction clear, needs a spec. Impl-Ready: spec exists or the fix is obvious. |
| **Size** | XS · S · M · L · XL | Effort. The Size field is the only home for it: there are no `size:*` labels. |

Who does Impl-Ready work is still a label: `ready-for-agent` or `ready-for-human` (see `triage-labels.md`). The Iteration field and `iteration:*` labels were retired; Priority exists but is not used.

### Status rule

- **Ready**: Readiness is Impl-Ready **and** the issue has no open blocker. This is the "startable now" column.
- **Backlog**: everything else. When an issue's last blocker closes, move it from Backlog to Ready.
- In progress, In review and Done work as usual. Closing an issue moves it to Done; archive Done items so the board shows open work only.

### Filing and merging

- One issue per cluster of related findings. Before filing, search open issues for the same file or behaviour and add a checklist line to the existing issue instead of opening a second one.
- New issues are added to the board automatically. Then set Theme, Phase, Readiness and Size, and add blocked-by links (see **Blocking** under Wayfinding operations below).
- To merge a duplicate, copy its text into the surviving issue, then `gh issue close <n> --duplicate-of <keep> --comment "Merged into #<keep>: ..."`.

### Commands

- **Field and option ids**: `gh project field-list 1 --owner wvanlief --format json`
- **Item id of an issue**: `gh project item-list 1 --owner wvanlief --format json --limit 500 --jq '.items[] | select(.content.number==<n>) | .id'`
- **Add an issue by hand** (if the automation missed it): `gh project item-add 1 --owner wvanlief --url <issue-url>`
- **Set a field**: `gh project item-edit --project-id <project-id> --id <item-id> --field-id <field-id> --single-select-option-id <option-id>`
- **Startable now**: `gh project item-list 1 --owner wvanlief --format json --limit 500 --jq '.items[] | select(.status=="Ready") | "\(.content.number) \(.phase) \(.content.title)"'`

## Pull requests as a triage surface

**PRs as a request surface: no.** _(Set to `yes` if this repo treats external PRs as feature requests; `/triage` reads this flag.)_

When set to `yes`, PRs run through the same labels and states as issues, using the `gh pr` equivalents:

- **Read a PR**: `gh pr view <number> --comments` and `gh pr diff <number>` for the diff.
- **List external PRs for triage**: `gh pr list --state open --json number,title,body,labels,author,authorAssociation,comments` then keep only `authorAssociation` of `CONTRIBUTOR`, `FIRST_TIME_CONTRIBUTOR`, or `NONE` (drop `OWNER`/`MEMBER`/`COLLABORATOR`).
- **Comment / label / close**: `gh pr comment`, `gh pr edit --add-label`/`--remove-label`, `gh pr close`.

GitHub shares one number space across issues and PRs, so a bare `#42` may be either — resolve with `gh pr view 42` and fall back to `gh issue view 42`.

## When a skill says "publish to the issue tracker"

Create a GitHub issue.

## When a skill says "fetch the relevant ticket"

Run `gh issue view <number> --comments`.

## Wayfinding operations

Used by `/wayfinder`. The **map** is a single issue with **child** issues as tickets.

- **Map**: a single issue labelled `wayfinder:map`, holding the Notes / Decisions-so-far / Fog body. `gh issue create --label wayfinder:map`.
- **Child ticket**: an issue linked to the map as a GitHub sub-issue (`gh api` on the sub-issues endpoint). Where sub-issues aren't enabled, add the child to a task list in the map body and put `Part of #<map>` at the top of the child body. Labels: `wayfinder:<type>` (`research`/`prototype`/`grilling`/`task`). Once claimed, the ticket is assigned to the driving dev.
- **Blocking**: GitHub's **native issue dependencies** — the canonical, UI-visible representation. Add an edge with `gh api --method POST repos/<owner>/<repo>/issues/<child>/dependencies/blocked_by -F issue_id=<blocker-db-id>`, where `<blocker-db-id>` is the blocker's numeric **database id** (`gh api repos/<owner>/<repo>/issues/<n> --jq .id`, _not_ the `#number` or `node_id`). GitHub reports `issue_dependencies_summary.blocked_by` (open blockers only — the live gate). Where dependencies aren't available, fall back to a `Blocked by: #<n>, #<n>` line at the top of the child body. A ticket is unblocked when every blocker is closed.
- **Frontier query**: list the map's open children (`gh issue list --state open`, scoped to the map's sub-issues / task list), drop any with an open blocker (`issue_dependencies_summary.blocked_by > 0`, or an open issue in the `Blocked by` line) or an assignee; first in map order wins.
- **Claim**: `gh issue edit <n> --add-assignee @me` — the session's first write.
- **Resolve**: `gh issue comment <n> --body "<answer>"`, then `gh issue close <n>`, then append a context pointer (gist + link) to the map's Decisions-so-far.
