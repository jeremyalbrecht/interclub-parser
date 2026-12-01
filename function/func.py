"""Knative HTTP function: sync FFBad interclub standings into Strapi.

One request runs the whole pass: fetch every team registered in Strapi, and
for each ``major`` team scrape its interclub league standings from
icbad.ffbad.org, then push the parsed leaderboards back to Strapi in a
single request.

Notes on the two systems this glues together:

* Only teams in the Strapi "default" (current) season are processed, and
  each team's league page URL is taken straight from its stored
  ``leaderboard.competition_id`` — no season switch, no link text matching
  against icbad.ffbad.org's sidebar. The URL is treated as the source of
  truth; keeping it current is Strapi's job, not the parser's.
* A standings page has either one table under a "Poule Unique" heading, or
  several ``table.classement-poule`` elements (one per pool) with no
  guaranteed 1:1 pairing to their headings — the code that follows mirrors
  what the live site actually returns, not an idealised schema.
* Strapi's update contract here is "PUT the whole team list back": every
  team's ``id`` key is stripped (id is not a writable field on PUT), the
  matching team(s)' ``leaderboard`` are replaced, and the entire list goes
  back in one request — not one PUT per team.
* Once Strapi has new data, the public site needs rebuilding: a successful
  run with at least one update dispatches the ``azure-augny-badminton-fr.yml``
  workflow on the site's own repo via GitHub's ``workflow_dispatch`` REST API.
  A failed dispatch is logged and reported, not raised — Strapi was already
  updated by that point, which is the part that actually matters.
"""

import json
import logging
from dataclasses import dataclass
from datetime import date
from typing import List

import httpx
from bs4 import BeautifulSoup

from function.club import (
    FIXTURE_HEADERS,
    FIXTURES_TAB,
    LINEUP_HEADERS,
    LINEUPS_TAB,
    lineup_rows,
    parse_lineup,
    PLAYER_HEADERS,
    PLAYERS_TAB,
    VENUE_HEADERS,
    VENUES_TAB,
    fixture_rows,
    new_venues,
    parse_club_teams,
    parse_team_page,
    player_rows,
    season_start_year,
)
from function.google_apis import Sheets, compute_route, service_account_token_async, toll_km

STRAPI_POPULATE_PARAMS = {
    "populate[0]": "teams",
    "populate[1]": "teams.leaderboard",
    "populate[2]": "teams.leaderboard.rows",
    "populate[3]": "teams.season",
    "populate[4]": "teams.images",
}

# The club's own icbad page lists every division it plays in; its team codes
# all start with this prefix. Distances are measured from the club's gym.
CLUB_URL = "https://icbad.ffbad.org/instance/CSJBAD57"
CLUB_CODE = "57-CSJBAD-"
CLUB_GYM_ADDRESS = "Salle Jean Dziedzic, 57685 Augny, France"

GITHUB_DISPATCH_REPO = "jeremyalbrecht/csjbad"
GITHUB_DISPATCH_WORKFLOW = "azure-augny-badminton-fr.yml"
GITHUB_DISPATCH_REF = "main"
GITHUB_DISPATCH_URL = (
    f"https://api.github.com/repos/{GITHUB_DISPATCH_REPO}/actions/"
    f"workflows/{GITHUB_DISPATCH_WORKFLOW}/dispatches"
)


@dataclass
class Team:
    name: str
    code: str
    logo: str


@dataclass
class Row:
    team: Team
    played: int
    won: int
    draw: int
    lost: int
    bonus: int
    penalties: int
    points: int


@dataclass
class Group:
    teams: List[Team]
    rows: List[Row]


@dataclass
class Competition:
    url: str
    name: str
    groups: List[Group]


def new():
    return InterclubUpdate()


# --------------------------------------------------------------------------
# Pure helpers — no I/O, so this is the easy half to test.
# --------------------------------------------------------------------------


def parse_group(table) -> Group:
    """One ``table.classement-poule`` into a Group.

    Cell indices are load-bearing, not incidental: 2=team name, 3=played,
    4=won, 5=draw, 6=lost, 7=forfeits (skipped, not surfaced by Strapi's
    schema), 8=bonus, 9=penalties, 10=points.
    """
    teams = []
    rows = []
    for tr in table.find_all("tr"):
        cells = tr.find_all("td")
        if len(cells) == 0:
            continue
        team = Team(name=cells[2].text.strip(), code="", logo="")
        row = Row(
            team=team,
            played=cells[3].text.strip(),
            won=cells[4].text.strip(),
            draw=cells[5].text.strip(),
            lost=cells[6].text.strip(),
            bonus=cells[8].text.strip(),
            penalties=cells[9].text.strip(),
            points=cells[10].text.strip(),
        )
        teams.append(team)
        rows.append(row)
    return Group(teams=teams, rows=rows)


def parse_competition(url, html) -> Competition:
    """A standings page into a Competition.

    A "Poule Unique" heading means a single group even though the page may
    carry other, unrelated tables further down (finals brackets, documents);
    otherwise every ``table.classement-poule`` on the page is one group.
    """
    soup = BeautifulSoup(html, "lxml")
    for title in soup.find_all("h2"):
        if "poule unique" in title.get_text(" ", strip=True).lower():
            table = soup.find("table", class_="classement-poule")
            return Competition(url=url, name="", groups=[parse_group(table)])

    tables = soup.find_all("table", class_="classement-poule")
    groups = [parse_group(table) for table in tables]
    return Competition(url=url, name="", groups=groups)


def leaderboard_from_group(competition_url, group: Group) -> dict:
    """Strapi's expected ``{"competition_id": ..., "rows": [...]}`` shape."""
    return {
        "competition_id": competition_url,
        "rows": [
            {"club": row.team.name, "won": row.won, "lost": row.lost, "total": row.points}
            for row in group.rows
        ],
    }


def apply_leaderboard(teams: List[dict], team: dict, competition: Competition) -> List[dict]:
    """``teams`` with the entry matching ``team`` (by ranking + season) given
    a freshly-scraped leaderboard.

    Matched by ranking + season name, not by Strapi id — the id isn't part of
    what a scrape identifies a team by. Returns a new list; does not mutate
    ``teams`` or its dicts, so a failed later team can never corrupt an
    earlier one's already-applied update.

    Raises ``IndexError`` if ``team["group"]`` doesn't correspond to a parsed
    group — that's a real data problem (Strapi's `group` disagreeing with how
    many pools the site shows), not something to paper over here.
    """
    group = competition.groups[int(team["group"]) - 1]
    leaderboard = leaderboard_from_group(competition.url, group)
    return [
        {**t, "leaderboard": leaderboard}
        if t["ranking"] == team["ranking"] and t["season"]["name"] == team["season"]["name"]
        else t
        for t in teams
    ]


def strip_ids(teams: List[dict]) -> List[dict]:
    """``teams`` with each entry's Strapi ``id`` removed — not a writable
    field on PUT."""
    return [{k: v for k, v in t.items() if k != "id"} for t in teams]


# --------------------------------------------------------------------------


class InterclubUpdate:
    """The function instance held by the Knative Python middleware."""

    _initialized = False

    def __init__(self, *, client_factory=None, token_provider=None, today=None):
        # Outbound HTTP arrives as a factory so tests never touch the network.
        self._client_factory = client_factory or (
            lambda: httpx.AsyncClient(follow_redirects=True, timeout=60.0)
        )
        # Google service-account token, and the date deciding the season —
        # both injectable for the same reason.
        self._token_provider = token_provider or service_account_token_async
        self._today = today or date.today
        self.sheet_id = self.sa = self.maps_key = None

    # -- Knative lifecycle ---------------------------------------------

    def start(self, cfg):
        self.api_url = cfg["API_URL"]
        self.api_token = cfg["API_TOKEN"]
        self.github_dispatch_token = cfg["GITHUB_DISPATCH_TOKEN"]
        # Optional: without them the carpool sheet sync is skipped, the
        # standings still run.
        self.sheet_id = cfg.get("GOOGLE_SHEET_ID")
        self.sa = cfg.get("GOOGLE_SA")
        self.maps_key = cfg.get("GOOGLE_MAPS_API_KEY")
        self._initialized = True
        logging.info("Interclub Update started for %s", self.api_url)

    async def handle(self, scope, receive, send):
        try:
            body = json.dumps(await self._run(), ensure_ascii=False).encode()
            status, content_type = 200, b"application/json"
        except Exception as e:
            logging.exception("Failed to update interclub standings")
            status, content_type, body = 500, b"text/plain", str(e).encode()

        await send({"type": "http.response.start", "status": status,
                    "headers": [[b"content-type", content_type]]})
        await send({"type": "http.response.body", "body": body})

    def stop(self):
        logging.info("Function stopping")

    def alive(self):
        return True, "Alive"

    def ready(self):
        return (True, "Ready") if self._initialized else (False, "Not initialized")

    # -- pipeline (orchestration only — the actual work is in the pure
    # helpers above and the network calls below) ------------------------

    async def _run(self):
        client = self._client_factory()
        try:
            teams = await self._fetch_teams(client)
            working = teams
            updated, skipped, failed = [], [], []

            for team in teams:
                if not team.get("major") or not team.get("season", {}).get("default"):
                    continue
                team_id = team.get("icbad_id") or team.get("ranking") or team.get("id")
                competition_url = (team.get("leaderboard") or {}).get("competition_id")

                if not competition_url:
                    logging.warning("No competition_id set for %s", team_id)
                    skipped.append(team_id)
                    continue

                try:
                    competition_html = await self._fetch_page(client, competition_url)
                    competition = parse_competition(competition_url, competition_html)
                    working = apply_leaderboard(working, team, competition)
                except (IndexError, ValueError, KeyError):
                    logging.exception("Failed to apply parsed standings for %s", team_id)
                    failed.append(team_id)
                    continue
                except Exception:
                    logging.exception("Failed to fetch/parse %s for %s", competition_url, team_id)
                    failed.append(team_id)
                    continue

                updated.append(team_id)

            # One request for every update, not one per team — the working
            # list already carries every successful team's leaderboard.
            dispatched = False
            if updated:
                await self._push_teams(client, strip_ids(working))
                dispatched = await self._dispatch_rebuild(client)

            # Independent of the standings: a failure here is reported, never
            # raised — same stance as the rebuild dispatch.
            try:
                sheets = await self._sync_sheet(client)
            except Exception as e:
                logging.exception("Failed to sync the interclub sheet")
                sheets = {"error": str(e)}

            return {"updated": updated, "skipped": skipped, "failed": failed,
                     "dispatched": dispatched, "sheets": sheets}
        finally:
            await client.aclose()

    async def _sync_sheet(self, client):
        """Writes the club's teams, players and fixtures to the members' app
        spreadsheet (augny-cashier's carpool claims read them).

        ``IC Rencontres`` and ``IC Joueurs`` are machine-owned and fully
        rewritten. ``IC Lieux`` only ever gets NEW venues appended, with their
        road distance from Google Routes and the km on toll roads from IGN
        (the price is the treasurer's to type) — existing rows may
        hold the treasurer's corrections and are never touched. A venue whose
        route fails is not appended, so the next run retries it.
        """
        if not (self.sheet_id and self.sa):
            return {"skipped": "GOOGLE_SHEET_ID / GOOGLE_SA not configured"}

        start = season_start_year(self._today())
        teams = parse_club_teams(await self._fetch_page(client, CLUB_URL), CLUB_CODE)
        if not teams:
            raise ValueError(f"No {CLUB_CODE}* team found on {CLUB_URL}")

        fixtures, players, lineups, failed = [FIXTURE_HEADERS], [PLAYER_HEADERS], [LINEUP_HEADERS], []
        today = self._today().isoformat()
        for team in teams:
            try:
                team_players, team_fixtures = parse_team_page(
                    await self._fetch_page(client, team.url), team.code, start)
                # Match sheets of fixtures already played: who was there.
                team_lineups = []
                for f in team_fixtures:
                    if f.sheet_url and f.date and f.date <= today:
                        licences = parse_lineup(await self._fetch_page(client, f.sheet_url))
                        team_lineups += lineup_rows(team, f, licences, team_players)
            except Exception:
                logging.exception("Failed to fetch/parse team %s", team.url)
                failed.append(team.label)
                continue
            fixtures += fixture_rows(team, team_fixtures, start)
            players += player_rows(team, team_players)
            lineups += team_lineups
        # A partial rewrite would make a team's matchdays vanish from the claim
        # form; keeping last run's data is the better failure.
        if failed:
            return {"error": "team pages failed, sheet left unchanged", "failed": failed}

        sheets = Sheets(client, self.sheet_id, await self._token_provider(self.sa))
        title, tabs = await sheets.metadata()
        season = f"{start % 100:02d}/{(start + 1) % 100:02d}"
        if season not in title:
            # Each season has its own spreadsheet: never write into last year's.
            raise ValueError(f"Spreadsheet « {title} » is not the {season} one")
        missing = [t for t in (FIXTURES_TAB, PLAYERS_TAB, LINEUPS_TAB, VENUES_TAB) if t not in tabs]
        if missing:
            await sheets.add_tabs(missing)

        await sheets.replace(FIXTURES_TAB, fixtures)
        await sheets.replace(PLAYERS_TAB, players)
        await sheets.replace(LINEUPS_TAB, lineups)

        known = [] if VENUES_TAB in missing else await sheets.column(VENUES_TAB)
        added, venue_errors = [], []
        rows = [] if known else [VENUE_HEADERS]
        for venue in new_venues(fixtures[1:], known[1:]):
            if not self.maps_key:
                venue_errors.append({"venue": venue, "error": "GOOGLE_MAPS_API_KEY not configured"})
                continue
            try:
                where = f"{venue}, France"
                km_out, start_pt, end_pt = await compute_route(client, self.maps_key, CLUB_GYM_ADDRESS, where)
                km_back, _, _ = await compute_route(client, self.maps_key, where, CLUB_GYM_ADDRESS)
            except Exception as e:
                logging.exception("Route failed for %s", venue)
                venue_errors.append({"venue": venue, "error": str(e)})
                continue
            # Google does not price French tolls: detect them through IGN and
            # leave the price to the treasurer (« Péage A/R »). An unchecked
            # venue is left blank too, which the app treats as « à renseigner ».
            try:
                tolled = await toll_km(client, start_pt, end_pt) if km_out else 0.0
                note = "Autoroute à péage : renseigner « Péage A/R »" if tolled else ""
            except Exception as e:
                logging.exception("IGN toll check failed for %s", venue)
                tolled, note = "", f"Péage non vérifié ({e}) : renseigner « Péage A/R », 0 si aucun"
            lat_lng = ",".join(reversed(end_pt.split(","))) if end_pt else ""
            rows.append([venue, lat_lng, km_out, km_back, tolled, "", "", note])
            added.append(venue)
        if len(rows) > (0 if known else 1):
            await sheets.append(VENUES_TAB, rows)

        return {
            "teams": [t.label for t in teams],
            "fixtures": len(fixtures) - 1,
            "players": len(players) - 1,
            "lineup_rows": len(lineups) - 1,
            "venues_added": added,
            "venue_errors": venue_errors,
        }

    # -- network I/O — thin, single-purpose, easy to fake in tests ------

    async def _fetch_teams(self, client):
        resp = await client.get(self.api_url, params=STRAPI_POPULATE_PARAMS,
                                 headers=self._auth_headers())
        resp.raise_for_status()
        return resp.json()["data"]["teams"]

    async def _push_teams(self, client, teams):
        resp = await client.put(
            self.api_url,
            json={"data": {"teams": teams}},
            headers=self._auth_headers() | {"Content-Type": "application/json"},
        )
        resp.raise_for_status()
        logging.info("Pushed %d team(s) to Strapi", len(teams))

    async def _fetch_page(self, client, url, params=None):
        resp = await client.get(url, params=params)
        resp.raise_for_status()
        return resp.text

    async def _dispatch_rebuild(self, client):
        """Trigger the site's rebuild workflow. Never raises — a failed
        dispatch is logged and reflected in the response, not fatal: Strapi
        was already updated by the time this runs."""
        try:
            resp = await client.post(
                GITHUB_DISPATCH_URL,
                json={"ref": GITHUB_DISPATCH_REF},
                headers={
                    "Authorization": f"Bearer {self.github_dispatch_token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
            resp.raise_for_status()
        except Exception:
            logging.exception("Failed to dispatch %s/%s", GITHUB_DISPATCH_REPO,
                               GITHUB_DISPATCH_WORKFLOW)
            return False
        logging.info("Dispatched %s/%s", GITHUB_DISPATCH_REPO, GITHUB_DISPATCH_WORKFLOW)
        return True

    def _auth_headers(self):
        return {"Authorization": f"Bearer {self.api_token}"}
