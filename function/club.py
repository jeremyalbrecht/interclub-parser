"""Pure parsing of the club's interclub teams on icbad.ffbad.org.

Feeds the carpool claims of the club's member app (augny-cashier): which team
plays where and when, and which licensed players belong to which team.

Entry point is the club's own page (``/instance/<CLUB>``), which lists every
division the club is engaged in — departmental AND regional — each under an
``<h2 id="tableauN">`` heading followed by its standings table. That is one
page for the whole club, with no dependency on Strapi (whose teams are only
the ``major`` ones shown on the public site).

No I/O here: HTML in, plain data out.
"""

import re
from dataclasses import dataclass
from datetime import date
from typing import List, Optional

from bs4 import BeautifulSoup

TEAM_URL_RE = re.compile(r"^https://icbad\.ffbad\.org/equipe/\d+$")
CODE_RE = re.compile(r"\(([0-9A-Z]{2,3}-[A-Z0-9]+-\d+)\)")
FIXTURE_DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2})(?:\s*à\s*(\d{1,2}[:h]\d{2}))?")


@dataclass
class ClubTeam:
    url: str
    code: str
    division: str

    @property
    def label(self) -> str:
        """Unique per team: a club has a « 57-CSJBAD-1 » in several divisions."""
        return f"{self.division} ({self.code})"


@dataclass
class Player:
    licence: str
    name: str
    sex: str = ""  # "F" / "H" from the row's icon, "" when absent


@dataclass
class Fixture:
    round: str
    date: Optional[str]  # ISO, None when the page has no date yet
    time: str
    venue: str
    opponent: str
    sheet_url: str = ""  # /rencontre/<id>, the match sheet with the lineup


def _text(node) -> str:
    return " ".join(node.get_text(" ", strip=True).split()) if node else ""


def division_name(heading: str) -> str:
    """``Interclubs Comité 57 D1 - 2026/2027 - Poule Unique`` → ``Comité 57 D1 - Poule Unique``."""
    name = re.sub(r"^Interclubs\s+", "", heading.strip())
    name = re.sub(r"\s*-\s*\d{4}/\d{4}", "", name)
    return " ".join(name.split())


def parse_club_teams(html: str, club_code: str) -> List[ClubTeam]:
    """Every team of the club, one per (division, code).

    ``club_code`` is the prefix of the club's team codes (``57-CSJBAD-``); a
    section's standings also list the opponents, which are skipped.
    """
    soup = BeautifulSoup(html, "lxml")
    teams: List[ClubTeam] = []
    seen = set()
    for heading in soup.find_all("h2", id=re.compile(r"^tableau\d+$")):
        division = division_name(_text(heading))
        # The section runs until the next tableau heading.
        for node in heading.find_all_next():
            if node.name == "h2" and node.get("id", "").startswith("tableau"):
                break
            if node.name != "a" or not TEAM_URL_RE.match(node.get("href", "")):
                continue
            match = CODE_RE.search(_text(node))
            if not match or not match.group(1).startswith(club_code):
                continue
            key = (division, node["href"])
            if key in seen:
                continue
            seen.add(key)
            teams.append(ClubTeam(url=node["href"], code=match.group(1), division=division))
    return teams


def season_start_year(today: date) -> int:
    """Interclubs seasons run September → June; August belongs to the next one."""
    return today.year if today.month >= 8 else today.year - 1


def fixture_date(raw: str, start_year: int):
    """``Le 04/10 à 10:00`` → (``2026-10-04``, ``10:00``). The page omits the
    year: September–December are the season's first year, the rest the second."""
    m = FIXTURE_DATE_RE.search(raw)
    if not m:
        return None, ""
    day, month = int(m.group(1)), int(m.group(2))
    year = start_year if month >= 8 else start_year + 1
    try:
        iso = date(year, month, day).isoformat()
    except ValueError:
        return None, ""
    return iso, (m.group(3) or "").replace("h", ":")


def _table_after(soup, title: str):
    for h2 in soup.find_all("h2"):
        if _text(h2).lower() == title.lower():
            return h2.find_next("table")
    return None


def parse_team_page(html: str, team_code: str, start_year: int):
    """A team page → (players, fixtures).

    Players: licence (column « Licence ») and name (the ``/joueur/`` link).
    Fixtures: round, date, venue, and the opponent — the side of the result
    that isn't this team (a derby between two of the club's teams still has
    one of each).
    """
    soup = BeautifulSoup(html, "lxml")

    players: List[Player] = []
    table = _table_after(soup, "Liste des joueurs")
    for tr in table.find_all("tr") if table else []:
        link = tr.find("a", href=re.compile(r"/joueur/"))
        cells = tr.find_all("td")
        if not link or len(cells) < 2:
            continue
        licence = _text(cells[1])
        if not licence.isdigit():
            licence = link["href"].rstrip("/").rsplit("/", 1)[-1]
        icon = tr.find("i", class_=re.compile(r"fa-(fe)?male"))
        classes = " ".join(icon.get("class", [])) if icon else ""
        sex = "F" if "fa-female" in classes else "H" if "fa-male" in classes else ""
        players.append(Player(licence=licence, name=_text(link), sex=sex))

    fixtures: List[Fixture] = []
    table = _table_after(soup, "Rencontres")
    for tr in table.find_all("tr") if table else []:
        cells = tr.find_all("td")
        if len(cells) < 6:
            continue
        iso, time = fixture_date(_text(cells[1]), start_year)
        sides = [_text(cells[3]), _text(cells[5])]
        others = [s for s in sides if f"({team_code})" not in s]
        fixtures.append(
            Fixture(
                round=_text(cells[0]),
                date=iso,
                time=time,
                venue=_text(cells[2]),
                opponent=others[0] if others else sides[-1],
                sheet_url=(cells[1].find("a", href=re.compile(r"/rencontre/\d+")) or {}).get("href", ""),
            )
        )
    return players, fixtures


# --------------------------------------------------------------------------
# Sheet rows — the column order is the contract with augny-cashier
# (server/utils/carpool/matchdays.ts).
# --------------------------------------------------------------------------

FIXTURES_TAB = "IC Rencontres"
PLAYERS_TAB = "IC Joueurs"
VENUES_TAB = "IC Lieux"

FIXTURE_HEADERS = ["Saison", "Équipe", "Division", "URL", "Journée", "Date", "Heure", "Lieu", "Adversaire"]
PLAYER_HEADERS = ["Équipe", "Licence", "Nom", "Sexe"]
# Who actually played a fixture, from its match sheet: the carpool form only
# offers these players for that day.
LINEUPS_TAB = "IC Compositions"
LINEUP_HEADERS = ["Équipe", "Date", "Journée", "Licence"]
# « Km retenu A/R » and « Péage A/R » are the treasurer's: the parser leaves
# them blank, and the app prefers them when filled.
VENUE_HEADERS = [
    "Lieu", "Coordonnées arrivée", "Km aller", "Km retour", "Km à péage",
    "Km retenu A/R", "Péage A/R", "Note",
]


def season_label(start_year: int) -> str:
    return f"{start_year}/{start_year + 1}"


def fixture_rows(team: ClubTeam, fixtures: List[Fixture], start_year: int) -> List[list]:
    return [
        [season_label(start_year), team.label, team.division, team.url,
         f.round, f.date or "", f.time, f.venue, f.opponent]
        for f in fixtures
    ]


def player_rows(team: ClubTeam, players: List[Player]) -> List[list]:
    return [[team.label, p.licence, p.name, p.sex] for p in players]


def parse_lineup(html: str) -> List[str]:
    """Every licence on a match sheet (/rencontre/<id>), both teams. The caller
    keeps the ones on its own roster; a player link is the only reliable cue,
    the sheet lays sides out in nested tables."""
    found = re.findall(r"/joueur/(\d+)", html)
    return list(dict.fromkeys(found))


def lineup_rows(team: ClubTeam, fixture: Fixture, licences: List[str], roster: List[Player]) -> List[list]:
    own = {p.licence for p in roster}
    return [[team.label, fixture.date or "", fixture.round, l] for l in licences if l in own]


def normalise_venue(name: str) -> str:
    """Same join key as the app's ``normaliseVenue``."""
    return " ".join(name.split()).lower()


def new_venues(fixture_rows_: List[list], known: List[str]) -> List[str]:
    """Venues in the fixtures that the ``IC Lieux`` tab doesn't have yet, in
    first-seen order. Existing rows are never rewritten — the treasurer may
    have corrected them by hand."""
    seen = {normalise_venue(v) for v in known if v}
    out = []
    for row in fixture_rows_:
        venue = row[7]
        key = normalise_venue(venue)
        if venue and key not in seen:
            seen.add(key)
            out.append(venue)
    return out
