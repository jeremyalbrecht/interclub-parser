"""Thin Google API calls: Sheets (write the IC tabs) and Routes (distance +
toll price). Each method is one HTTP request on the injected httpx client, so
tests fake them the same way as the icbad and Strapi calls.
"""

import asyncio
import base64
import json
from typing import List, Optional
from urllib.parse import quote

SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"
ROUTES_API = "https://routes.googleapis.com/directions/v2:computeRoutes"
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"


def service_account_token(sa_base64: str) -> str:
    """OAuth access token for the service account (same base64 JSON as the
    app's ``NUXT_SA``). google-auth's refresh is blocking, hence the thread."""
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    info = json.loads(base64.b64decode(sa_base64))
    creds = service_account.Credentials.from_service_account_info(info, scopes=[SHEETS_SCOPE])
    creds.refresh(Request())
    return creds.token


async def service_account_token_async(sa_base64: str) -> str:
    return await asyncio.to_thread(service_account_token, sa_base64)


def _range(tab: str, cells: str) -> str:
    return quote(f"'{tab}'!{cells}", safe="")


class Sheets:
    def __init__(self, client, spreadsheet_id: str, token: str):
        self.client = client
        self.base = f"{SHEETS_API}/{spreadsheet_id}"
        self.headers = {"Authorization": f"Bearer {token}"}

    async def metadata(self):
        """(title, [tab names])."""
        resp = await self.client.get(
            self.base,
            params={"fields": "properties.title,sheets.properties.title"},
            headers=self.headers,
        )
        resp.raise_for_status()
        body = resp.json()
        return body["properties"]["title"], [s["properties"]["title"] for s in body.get("sheets", [])]

    async def add_tabs(self, names: List[str]):
        resp = await self.client.post(
            f"{self.base}:batchUpdate",
            json={"requests": [{"addSheet": {"properties": {"title": n}}} for n in names]},
            headers=self.headers,
        )
        resp.raise_for_status()

    async def replace(self, tab: str, rows: List[list]):
        """Clear the tab, then write ``rows`` (header included) from A1. RAW, so
        ISO dates and zero-padded licences are stored as typed."""
        resp = await self.client.post(f"{self.base}/values/{_range(tab, 'A:Z')}:clear", json={}, headers=self.headers)
        resp.raise_for_status()
        resp = await self.client.put(
            f"{self.base}/values/{_range(tab, 'A1')}",
            params={"valueInputOption": "RAW"},
            json={"values": rows},
            headers=self.headers,
        )
        resp.raise_for_status()

    async def column(self, tab: str, col: str = "A") -> List[str]:
        resp = await self.client.get(f"{self.base}/values/{_range(tab, f'{col}:{col}')}", headers=self.headers)
        resp.raise_for_status()
        return [r[0] if r else "" for r in resp.json().get("values", [])]

    async def append(self, tab: str, rows: List[list]):
        resp = await self.client.post(
            f"{self.base}/values/{_range(tab, 'A1')}:append",
            params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
            json={"values": rows},
            headers=self.headers,
        )
        resp.raise_for_status()


def parse_route(body: dict):
    """computeRoutes response → (km, start "lon,lat", end "lon,lat").

    Google Routes does NOT price French tolls (an A4 route comes back with an
    empty ``travelAdvisory``), so only the distance and the endpoints are read;
    tolls are detected through IGN (``parse_ign_toll_km``).
    """
    route = (body.get("routes") or [None])[0]
    if route is None:
        raise ValueError("Aucun itinéraire trouvé")
    # proto3 omits zero values: a venue at the club's own gym has no distanceMeters.
    km = round(route.get("distanceMeters", 0) / 1000, 1)
    legs = route.get("legs") or [{}]

    def point(loc):
        ll = (loc or {}).get("latLng") or {}
        return f"{ll['longitude']:.6f},{ll['latitude']:.6f}" if ll else ""

    return km, point(legs[0].get("startLocation")), point(legs[-1].get("endLocation"))


async def compute_route(client, api_key: str, origin: str, destination: str):
    resp = await client.post(
        ROUTES_API,
        json={
            "origin": {"address": origin},
            "destination": {"address": destination},
            "travelMode": "DRIVE",
            "languageCode": "fr-FR",
            "regionCode": "FR",
        },
        headers={
            "X-Goog-Api-Key": api_key,
            "X-Goog-FieldMask": "routes.distanceMeters,routes.legs.startLocation,routes.legs.endLocation",
        },
    )
    resp.raise_for_status()
    return parse_route(resp.json())


# IGN Géoplateforme — free, no key. Its BD TOPO graph tags every road section
# with `acces_vehicule_leger`, « A péage » on toll motorways.
IGN_ROUTE_API = "https://data.geopf.fr/navigation/itineraire"


def parse_ign_toll_km(body: dict) -> float:
    total = 0.0
    for portion in body.get("portions", []):
        for step in portion.get("steps", []):
            if (step.get("attributes") or {}).get("acces_vehicule_leger") == "A péage":
                total += float(step.get("distance", 0))
    return round(total, 1)


async def toll_km(client, start: str, end: str) -> float:
    """Km on toll roads along IGN's fastest car route, ``start``/``end`` as "lon,lat"."""
    resp = await client.get(
        IGN_ROUTE_API,
        params={
            "resource": "bdtopo-pgr",
            "start": start,
            "end": end,
            "profile": "car",
            "optimization": "fastest",
            "getSteps": "true",
            "distanceUnit": "kilometer",
            "waysAttributes": "acces_vehicule_leger",
        },
    )
    resp.raise_for_status()
    return parse_ign_toll_km(resp.json())
