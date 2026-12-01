"""Club teams → the members' app spreadsheet (carpool claims).

Fixtures are real icbad.ffbad.org pages, trimmed, with every player's name and
licence replaced by fakes (this repository is public).
"""

from datetime import date
from urllib.parse import unquote

import pytest

from conftest import FakeClient, FakeResponse, fixture_text
from function.club import (
    VENUE_HEADERS,
    lineup_rows,
    parse_lineup,
    ClubTeam,
    division_name,
    fixture_date,
    fixture_rows,
    new_venues,
    parse_club_teams,
    parse_team_page,
    season_start_year,
)
from function.func import CLUB_URL, InterclubUpdate
from function.google_apis import parse_ign_toll_km, parse_route

CLUB = fixture_text("club.html")
TEAM = fixture_text("equipe.html")
SHEET = fixture_text("rencontre.html")
# The fixture team page has 6 fixtures played by 2026-12-01 (J1–J6): each
# one's match sheet is fetched right after the team page.
PLAYED = 6


def team_pages():
    return [FakeResponse(text=TEAM)] + [FakeResponse(text=SHEET)] * PLAYED


def test_lists_only_the_clubs_own_teams_with_their_division():
    teams = parse_club_teams(CLUB, "57-CSJBAD-")
    assert [(t.code, t.division) for t in teams] == [
        ("57-CSJBAD-1", "Régionaux GEST R2 - Poule C"),
        ("57-CSJBAD-2", "Comité 57 D1 - Poule Unique"),
    ]
    assert teams[1].url == "https://icbad.ffbad.org/equipe/76289"
    assert teams[1].label == "Comité 57 D1 - Poule Unique (57-CSJBAD-2)"


def test_division_name_drops_prefix_and_season():
    assert division_name("Interclubs Comité 57 D1 Féminin - 2026/2027 - Poule Unique") == "Comité 57 D1 Féminin - Poule Unique"


@pytest.mark.parametrize("today,year", [(date(2026, 12, 1), 2026), (date(2027, 3, 1), 2026), (date(2027, 8, 20), 2027)])
def test_season_starts_in_august(today, year):
    assert season_start_year(today) == year


def test_fixture_date_infers_the_year_from_the_season():
    assert fixture_date("Le 04/10 à 10:00", 2026) == ("2026-10-04", "10:00")
    assert fixture_date("Le 17/01 à 14:00", 2026) == ("2027-01-17", "14:00")
    assert fixture_date("Date à définir", 2026) == (None, "")


def test_team_page_gives_players_and_fixtures():
    players, fixtures = parse_team_page(TEAM, "57-CSJBAD-2", 2026)
    assert len(players) == 13
    assert players[0].licence == "90000001"
    assert players[0].name == "JoueurA TEST"
    assert [p.sex for p in players].count("F") == 6 and players[3].sex == "H"
    assert fixtures[2].sheet_url == "https://icbad.ffbad.org/rencontre/784015"
    assert len(fixtures) == 10
    j3 = fixtures[2]
    assert (j3.round, j3.date, j3.time) == ("J3", "2026-11-08", "10:00")
    assert j3.venue == "Gymnase Pierre de Coubertin, 57200 Sarreguemines"
    # Augny was the away side here: the opponent is the home team.
    assert j3.opponent == "Badminton Club de Sarrebourg (57-BCS-1)"
    assert fixtures[0].opponent == "Sarreguemines Badminton Club (57-SBC-1)"


def test_lineup_keeps_only_the_teams_own_players_once():
    players, fixtures = parse_team_page(TEAM, "57-CSJBAD-2", 2026)
    team = ClubTeam(url="u", code="57-CSJBAD-2", division="D1")
    rows = lineup_rows(team, fixtures[2], parse_lineup(SHEET), players)
    assert rows == [
        ["D1 (57-CSJBAD-2)", "2026-11-08", "J3", "90000004"],
        ["D1 (57-CSJBAD-2)", "2026-11-08", "J3", "90000001"],
        ["D1 (57-CSJBAD-2)", "2026-11-08", "J3", "90000002"],
    ]


def test_new_venues_only_returns_unknown_ones_once():
    team = ClubTeam(url="u", code="57-CSJBAD-2", division="D1")
    _, fixtures = parse_team_page(TEAM, "57-CSJBAD-2", 2026)
    rows = fixture_rows(team, fixtures, 2026)
    assert new_venues(rows, ["augny salle jean  dziedzic, 57685 augny"]) == [
        "Gymnase Pierre de Coubertin, 57200 Sarreguemines",
        "Gymnase des Carrières, 57070 METZ",
        "COSEC Sarrebourg, 57400 sarrebourg",
        "CUVRY-Salle multisports, CUVRY",
    ]


def test_parse_route_reads_distance_and_endpoints():
    body = {"routes": [{
        "distanceMeters": 88834,
        "legs": [{"startLocation": {"latLng": {"latitude": 49.0599, "longitude": 6.1249}},
                  "endLocation": {"latLng": {"latitude": 49.108505, "longitude": 7.04949}}}],
    }]}
    assert parse_route(body) == (88.8, "6.124900,49.059900", "7.049490,49.108505")


def test_parse_route_reads_a_zero_distance_as_zero():
    # The club's own gym: Google omits proto3 zero values entirely.
    assert parse_route({"routes": [{}]})[0] == 0.0


def test_ign_toll_km_sums_toll_sections_only():
    body = {"portions": [{"steps": [
        {"distance": "60.9", "attributes": {"acces_vehicule_leger": "A péage"}},
        {"distance": "11.6", "attributes": {"acces_vehicule_leger": "Libre"}},
        {"distance": "1.3", "attributes": {"acces_vehicule_leger": "A péage"}},
    ]}]}
    assert parse_ign_toll_km(body) == 62.2


# --------------------------------------------------------------------------
# The whole sync, on a fake client.
# --------------------------------------------------------------------------

def route(km):
    return FakeResponse(json_body={"routes": [{
        "distanceMeters": km * 1000,
        "legs": [{"startLocation": {"latLng": {"latitude": 49.06, "longitude": 6.12}},
                  "endLocation": {"latLng": {"latitude": 49.1, "longitude": 7.0}}}],
    }]})


def ign(toll):
    return FakeResponse(json_body={"portions": [{"steps": [
        {"distance": str(toll), "attributes": {"acces_vehicule_leger": "A péage"}},
    ]}]})


def updater_with(client, title="Dettes adhérents 26/27"):
    async def token(_sa):
        return "tok"
    u = InterclubUpdate(client_factory=lambda: client, token_provider=token, today=lambda: date(2026, 12, 1))
    u.sheet_id, u.sa, u.maps_key = "SHEET", "c2E=", "KEY"
    return u, title


@pytest.mark.asyncio
async def test_sync_rewrites_fixtures_and_players_and_appends_only_new_venues():
    known_venues = ["Lieu", "Augny Salle Jean Dziedzic, 57685 Augny", "Gymnase des Carrières, 57070 METZ",
                    "COSEC Sarrebourg, 57400 sarrebourg", "CUVRY-Salle multisports, CUVRY"]
    client = FakeClient(
        get_responses=[
            FakeResponse(text=CLUB),
            *team_pages(),  # R2 team — same fixture page, fine for the test
            *team_pages(),
            FakeResponse(json_body={"properties": {"title": "Dettes adhérents 26/27"},
                                    "sheets": [{"properties": {"title": t}} for t in ("Joueurs", "IC Rencontres", "IC Joueurs", "IC Compositions", "IC Lieux")]}),
            FakeResponse(json_body={"values": [[v] for v in known_venues]}),
            ign(64.7),                        # Sarreguemines: A4
        ],
        post_responses=[
            FakeResponse(), FakeResponse(), FakeResponse(),  # clear ×3 (interleaved with the PUTs)
            route(89), route(88),             # Sarreguemines out + back
            FakeResponse(),                   # append
        ],
        put_responses=[FakeResponse(), FakeResponse(), FakeResponse()],
    )
    updater, _ = updater_with(client)
    result = await updater._sync_sheet(client)

    assert result["fixtures"] == 20 and result["players"] == 26
    # 3 of the team's players on each of the 6 sheets, for both teams.
    assert result["lineup_rows"] == 2 * PLAYED * 3
    lineups_put = client.put_calls[2]
    assert "IC Compositions" in unquote(lineups_put["url"])
    assert lineups_put["json"]["values"][0] == ["Équipe", "Date", "Journée", "Licence"]
    assert result["venues_added"] == ["Gymnase Pierre de Coubertin, 57200 Sarreguemines"]
    assert client.get_calls[0]["url"] == CLUB_URL
    fixtures_put = client.put_calls[0]
    assert "IC Rencontres" in unquote(fixtures_put["url"]) and fixtures_put["params"] == {"valueInputOption": "RAW"}
    assert fixtures_put["json"]["values"][0][:2] == ["Saison", "Équipe"]
    append = client.post_calls[-1]
    assert unquote(append["url"]).endswith("'IC Lieux'!A1:append")
    assert append["json"]["values"] == [[
        "Gymnase Pierre de Coubertin, 57200 Sarreguemines", "49.100000,7.000000", 89.0, 88.0, 64.7, "", "",
        "Autoroute à péage : renseigner « Péage A/R »",
    ]]
    # The toll check runs on IGN between the endpoints Google resolved.
    assert client.get_calls[-1]["params"]["start"] == "6.120000,49.060000"
    assert client.get_calls[-1]["params"]["end"] == "7.000000,49.100000"
    # Routes are computed from the club's gym, with the API key.
    assert client.post_calls[3]["json"]["origin"]["address"].startswith("Salle Jean Dziedzic")
    assert client.post_calls[3]["headers"]["X-Goog-Api-Key"] == "KEY"


@pytest.mark.asyncio
async def test_sync_refuses_another_seasons_spreadsheet():
    client = FakeClient(get_responses=[
        FakeResponse(text=CLUB), *team_pages(), *team_pages(),
        FakeResponse(json_body={"properties": {"title": "Dettes adhérents 25/26"}, "sheets": []}),
    ])
    updater, _ = updater_with(client)
    with pytest.raises(ValueError, match="not the 26/27 one"):
        await updater._sync_sheet(client)
    assert client.put_calls == [] and client.post_calls == []


@pytest.mark.asyncio
async def test_sync_leaves_the_sheet_alone_when_a_team_page_fails():
    client = FakeClient(get_responses=[
        FakeResponse(text=CLUB), FakeResponse(status_code=500), *team_pages(),
    ])
    updater, _ = updater_with(client)
    result = await updater._sync_sheet(client)
    assert result["failed"] == ["Régionaux GEST R2 - Poule C (57-CSJBAD-1)"]
    assert client.put_calls == [] and client.post_calls == []


@pytest.mark.asyncio
async def test_sync_creates_missing_tabs_and_writes_the_venue_header_first():
    client = FakeClient(
        get_responses=[
            FakeResponse(text=CLUB), *team_pages(), *team_pages(),
            FakeResponse(json_body={"properties": {"title": "Dettes adhérents 26/27"}, "sheets": []}),
        ] + [ign(0)] * 5,
        # addSheet, clear ×3, then 5 venues × 2 routes, then append
        post_responses=[FakeResponse(), FakeResponse(), FakeResponse(), FakeResponse()]
        + [route(10)] * 10 + [FakeResponse()],
        put_responses=[FakeResponse(), FakeResponse(), FakeResponse()],
    )
    updater, _ = updater_with(client)
    result = await updater._sync_sheet(client)
    assert [r["addSheet"]["properties"]["title"] for r in client.post_calls[0]["json"]["requests"]] == ["IC Rencontres", "IC Joueurs", "IC Compositions", "IC Lieux"]
    values = client.post_calls[-1]["json"]["values"]
    assert values[0] == VENUE_HEADERS
    assert len(values) == 1 + len(result["venues_added"]) == 6
    assert values[1][4] == 0.0 and values[1][7] == ""  # toll-free: no note


@pytest.mark.asyncio
async def test_an_unchecked_toll_is_left_blank_for_the_treasurer():
    known = ["Lieu"] + [v for v in (
        "Augny Salle Jean Dziedzic, 57685 Augny", "Gymnase des Carrières, 57070 METZ",
        "COSEC Sarrebourg, 57400 sarrebourg", "CUVRY-Salle multisports, CUVRY")]
    client = FakeClient(
        get_responses=[
            FakeResponse(text=CLUB), *team_pages(), *team_pages(),
            FakeResponse(json_body={"properties": {"title": "Dettes adhérents 26/27"},
                                    "sheets": [{"properties": {"title": t}} for t in ("IC Rencontres", "IC Joueurs", "IC Compositions", "IC Lieux")]}),
            FakeResponse(json_body={"values": [[v] for v in known]}),
            FakeResponse(status_code=503),  # IGN down
        ],
        post_responses=[FakeResponse(), FakeResponse(), FakeResponse(), route(89), route(88), FakeResponse()],
        put_responses=[FakeResponse(), FakeResponse(), FakeResponse()],
    )
    updater, _ = updater_with(client)
    await updater._sync_sheet(client)
    row = client.post_calls[-1]["json"]["values"][0]
    assert row[4] == "" and row[7].startswith("Péage non vérifié")
