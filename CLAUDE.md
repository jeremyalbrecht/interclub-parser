# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Install dependencies (runtime + test)
pip install -e '.[dev]'

# Run tests
pytest -q

# Run a single test
pytest tests/test_func.py::test_run_updates_major_teams_in_a_single_put_and_dispatches_the_rebuild

# Run locally (outside container, recommended for development)
func run --builder=host

# Deploy to Knative cluster
func deploy --registry docker.io/jeremyalbrecht
```

## Architecture

A **Knative Python HTTP function** that scrapes interclub league standings from
icbad.ffbad.org and full-replaces the leaderboard of every `major` team in a
Strapi CMS entry.

### Knative lifecycle

`function/func.py` exposes `new()` returning an `InterclubUpdate`. The runtime calls:

- `start(cfg)` — receives `os.environ.copy()` as a dict on ASGI lifespan
  startup; reads `API_URL`/`API_TOKEN`/`GITHUB_DISPATCH_TOKEN`.
- `handle(scope, receive, send)` — a **raw ASGI handler**, not a convenience
  wrapper. It must `await send(...)` a `http.response.start` then a
  `http.response.body`. Every request runs the full pipeline unconditionally.
- `stop()` / `alive()` / `ready()` — lifecycle and health hooks.

### Pipeline

`handle()` → `_run()` orchestrates three kinds of code kept deliberately
separate:

- **Network I/O** (`_fetch_teams`, `_push_teams`, `_fetch_page`,
  `_dispatch_rebuild`) — thin async methods on `InterclubUpdate`, each
  doing exactly one HTTP call. Easy to fake in tests via `FakeClient`.
- **Pure logic** (module-level functions: `parse_group`, `parse_competition`,
  `leaderboard_from_group`, `apply_leaderboard`, `strip_ids`) — no I/O,
  take/return plain data, and are tested directly without touching
  `InterclubUpdate` at all.
- **Orchestration** (`_run`) — loops over major teams in the default
  season, calls the above, and sorts each team into
  `updated` / `skipped` / `failed`.

`_run`'s loop, per team that is `major` **and** whose `season.default` is
true (past-season teams are left alone):

1. The team's league URL is read straight from
   `team["leaderboard"]["competition_id"]` — no season-switch page, no
   text matching against the sidebar. A team with no stored URL is
   `skipped`, not an error. `_fetch_page` + `parse_competition` turn the
   HTML into a `Competition`.
2. `apply_leaderboard` merges the parsed standings into a **working copy** of
   the team list (returned, not mutated) — it's a pure dict transform, not a
   network call, so a bad merge (`IndexError` from a `group` number that
   doesn't match any parsed pool) is caught around just that call and the
   team is recorded as `failed` without discarding the working list built up
   from earlier teams.
3. Once the loop finishes, if anything was `updated`, `_push_teams` sends
   **one** `PUT` with the whole working list (ids stripped via `strip_ids`) —
   not one PUT per team. A team with nothing to update triggers no PUT call
   at all.
4. If (and only if) the PUT happened, `_dispatch_rebuild` fires a
   `workflow_dispatch` at `jeremyalbrecht/csjbad`'s
   `azure-augny-badminton-fr.yml` so the public site rebuilds with the new
   standings. It swallows its own exceptions and returns `False` on failure
   rather than raising — by the time it runs, Strapi has already been
   updated successfully, and a rebuild dispatch failing shouldn't turn that
   into a 500. Its outcome is surfaced as `"dispatched": bool` in the
   response instead.

### Constraints worth knowing

- **The `<td>` cell indices in `parse_group` are load-bearing**: 2=team name,
  3=played, 4=won, 5=draw, 6=lost, 7=forfeits (skipped — not part of Strapi's
  schema), 8=bonus, 9=penalties, 10=points. Verified against a live page on
  2026-08-12; don't "simplify" this into a header-driven lookup without
  re-checking the site still emits the same column order.
- **Strapi's update is a whole-list PUT, not a per-team PATCH**, and it
  happens once per run, after the loop — not once per team like the original
  script. `apply_leaderboard` is pure and non-mutating specifically so the
  working list can be threaded through the loop and built up incrementally
  without earlier teams' updates being at risk from a later team's failure.
- **Team matching is by `ranking` + `season.name`**, not by Strapi `id` — the
  Strapi payload is handled as plain dicts (no schema dataclasses), so a
  missing key surfaces as a `KeyError`, caught per-team around the fetch +
  `apply_leaderboard` and recorded as `failed` rather than aborting the run.
  Only a failure in `_fetch_teams` itself (e.g. Strapi auth rejected)
  propagates up to `handle()`'s top-level try/except as a 500.
- **The competition URL comes from Strapi, not from scraping the sidebar.**
  Each team's `leaderboard.competition_id` is treated as the source of
  truth; icbad.ffbad.org's season switcher and `<a class="link">` listing
  are no longer walked. Keeping that URL current is Strapi's job (one-time
  edit per team when a season rolls over), and the parser only looks at
  teams in the Strapi `default` season.

### Carpool sheet sync (`function/club.py`, `function/google_apis.py`)

A second, independent step of `_run()`: `_sync_sheet` writes the club's
teams, players and fixtures to the augny-cashier spreadsheet (tabs
`IC Rencontres`, `IC Joueurs`, `IC Lieux`). Its failure is reported under
`"sheets"`, never raised — Strapi must not suffer for it.

- **The column order is a contract** with augny-cashier's
  `server/utils/carpool/matchdays.ts` (`*_HEADERS` in `club.py`). Change both.
- **Team label = division + code** (`Comité 57 D1 - Poule Unique (57-CSJBAD-2)`):
  the club has a `57-CSJBAD-1` in several divisions.
- **Dates on icbad have no year**; `season_start_year` (Aug → Aug) supplies it.
- **Lineups (`IC Compositions`)**: for every fixture already played (date ≤
  today) the team page links its match sheet (`/rencontre/<id>`); every
  `/joueur/<licence>` on it that is on the team's own roster is a player of
  that day. The app only lets those players into a car. A failed sheet fails
  the team, so the tabs keep last run's data. `Sexe` (F/H) comes from the
  roster row's `fa-female` / `fa-male` icon.
- **`IC Lieux` is append-only from here.** The treasurer may correct a row
  (`Km retenu A/R`, `Péage retenu A/R`); never rewrite it. A venue whose
  Routes call fails is not appended, so the next run retries it.
- **Season guard:** the spreadsheet title must contain `26/27` for the
  2026-27 season — each season has its own spreadsheet.
- **Partial scrape = no write**: if one team page fails, the tabs keep last
  run's data rather than losing that team's matchdays.
- Test fixtures are real pages with **fake player names and licences**:
  this repository is public.

### Environment variables

See the table in `README.md`. Configured via `func.yaml` `run.envs`.

### Tests

`tests/test_func.py` uses `pytest-asyncio` in strict mode and makes **no
network calls**. The HTTP client arrives through a `client_factory` on
`InterclubUpdate.__init__`. Fakes live in `tests/conftest.py`; HTML/JSON
fixtures — real, trimmed pages from icbad.ffbad.org and a sample Strapi
payload — live in `tests/fixtures/`.
