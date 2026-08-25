"""Adapter over Kiwi.com's public GraphQL — returns normalized flight dicts.

Same surface as ff.py (`search(...)` -> list of normalized dicts), so cli.py
can swap backends with one flag.

Why a second backend: Google's payload has holes. Long-haul searches into
some airports (CNX among them) come back with zero itineraries even where a
one-stop ticket plainly exists, and the whole date reads as "no flights".
Kiwi answers those. Kiwi has its own hole in the other direction — it has
sold nothing touching Russia since 2022 — so the two are complements, not a
ranking.

The endpoint is the one kiwi.com's own front end calls. No key, no login,
no captcha as of 2026-08. It does want a browser TLS fingerprint, hence
curl_cffi's `impersonate` rather than plain requests.

Place ids are Kiwi's, not IATA. A bare three-letter code is read as an
airport (`SIN` -> `Airport:SIN`). Metro areas are cities and have no airport
id, so pass those through in Kiwi's own form: `City:moscow_ru`.

Normalized flight dict keys: see ff.py.
"""

from datetime import datetime

from curl_cffi import requests

ENDPOINT = "https://api.skypicker.com/umbrella/v2/graphql"

_HEADERS = {
    "content-type": "application/json",
    "origin": "https://www.kiwi.com",
    "referer": "https://www.kiwi.com/",
}

_SECTOR = """
  duration
  sectorSegments { segment {
    source { localTime station { code } }
    destination { localTime station { code } }
    carrier { name }
  } }
"""

_ONEWAY = """
query($search:SearchOnewayInput!,$filter:ItinerariesFilterInput!,$options:ItinerariesOptionsInput!){
  onewayItineraries(search:$search,filter:$filter,options:$options){
    __typename
    ... on Itineraries { itineraries { price { amount }
      ... on ItineraryOneWay { sector { %s } } } }
    ... on AppError { error: message }
  }
}
""" % _SECTOR

_RETURN = """
query($search:SearchReturnInput!,$filter:ItinerariesFilterInput!,$options:ItinerariesOptionsInput!){
  returnItineraries(search:$search,filter:$filter,options:$options){
    __typename
    ... on Itineraries { itineraries { price { amount }
      ... on ItineraryReturn { outbound { %s } inbound { %s } } } }
    ... on AppError { error: message }
  }
}
""" % (_SECTOR, _SECTOR)


class UnreadableResponse(RuntimeError):
    """Kiwi answered with something we could not read — NOT proof the route is empty."""


def _place(code):
    """'SIN' -> 'Airport:SIN'. 'City:moscow_ru' passes through untouched."""
    return code if ":" in code else f"Airport:{code.upper()}"


def _day(date):
    return {"start": f"{date}T00:00:00", "end": f"{date}T23:59:59"}


def _fmt_dt(local_time):
    """'2026-09-03T09:10:00' -> '9:10 AM on Thu, Sep 3'."""
    try:
        dt = datetime.fromisoformat(local_time)
    except (TypeError, ValueError):
        return ""
    return dt.strftime("%-I:%M %p on %a, %b %-d")


def _fmt_dur(seconds):
    if not seconds or seconds < 0:
        return ""
    h, m = divmod(int(seconds) // 60, 60)
    return f"{h} hr {m} min" if h else f"{m} min"


def _post(query, variables):
    try:
        res = requests.post(
            ENDPOINT,
            json={"query": query, "variables": variables},
            headers=_HEADERS,
            impersonate="chrome",
            timeout=60,
        )
    except Exception as e:
        raise UnreadableResponse(f"request failed: {e}") from e

    if res.status_code != 200:
        raise UnreadableResponse(f"HTTP {res.status_code}: {res.text[:120]}")

    try:
        body = res.json()
    except ValueError as e:
        raise UnreadableResponse(f"response is not JSON: {e}") from e

    if body.get("errors"):
        raise UnreadableResponse(str(body["errors"])[:200])

    data = body.get("data") or {}
    node = data.get("onewayItineraries") or data.get("returnItineraries")
    if node is None:
        raise UnreadableResponse("no itineraries field in response")
    if node.get("__typename") != "Itineraries":
        raise UnreadableResponse(f"{node.get('__typename')}: {node.get('error')}")

    # [] here is a real answer: Kiwi has nothing on this route/date.
    return node.get("itineraries") or []


def _segments(sector):
    return [s["segment"] for s in (sector or {}).get("sectorSegments", [])]


def _row(price_num, currency, sectors):
    """One itinerary (1 sector one-way, 2 sectors round trip) -> normalized dict."""
    segments = [s for sector in sectors for s in _segments(sector)]
    if not segments:
        raise UnreadableResponse("itinerary has no segments")

    carriers = []
    for s in segments:
        name = (s.get("carrier") or {}).get("name")
        if name and name not in carriers:
            carriers.append(name)

    # Stops within each sector; the turnaround between sectors is not a stop.
    stops = sum(max(0, len(_segments(sector)) - 1) for sector in sectors)
    duration = sum((sector or {}).get("duration") or 0 for sector in sectors)

    return {
        "price": f"{currency} {price_num}".strip(),
        "price_num": price_num,
        "airline": ", ".join(carriers),
        "stops": stops,
        "duration": _fmt_dur(duration),
        "departure": _fmt_dt(segments[0]["source"]["localTime"]),
        "arrival": _fmt_dt(segments[-1]["destination"]["localTime"]),
    }


def search(origin, dest, dep_date, return_date=None, currency="USD", nonstop=False):
    """Search one route/date. Returns normalized flight dicts (possibly []).

    [] means Kiwi sells nothing on this route/date. An unreadable answer
    raises UnreadableResponse instead, so callers never mistake one for the
    other. Network/parse errors propagate to the caller.
    """
    itinerary = {
        "source": {"ids": [_place(origin)]},
        "destination": {"ids": [_place(dest)]},
        "outboundDepartureDate": _day(dep_date),
    }
    if return_date:
        itinerary["inboundDepartureDate"] = _day(return_date)

    variables = {
        "search": {
            "itinerary": itinerary,
            "passengers": {
                "adults": 1, "children": 0, "infants": 0,
                "adultsHoldBags": [0], "adultsHandBags": [0],
            },
            "cabinClass": {"cabinClass": "ECONOMY", "applyMixedClasses": False},
        },
        "filter": {
            "allowChangeInboundDestination": True,
            "allowChangeInboundSource": True,
            "allowDifferentStationConnection": True,
            "enableSelfTransfer": True,
            "enableThrowAwayTicketing": True,
            "enableTrueHiddenCity": True,
            "transportTypes": ["FLIGHT"],
            "contentProviders": ["KIWI", "FRESH", "KAYAK"],
            "flightsApiLimit": 25,
            "limit": 20,
        },
        "options": {
            "sortBy": "PRICE",
            "mergePriceDiffRule": "INCREASED",
            "currency": currency.lower(),
            "locale": "en",
            "market": "us",
            "partner": "skypicker",
            "partnerMarket": "us",
            "affilID": "skypicker",
            "storeSearch": False,
            "searchStrategy": "REDUCED",
            "abTestInput": {},
            "serverToken": None,
        },
    }
    if nonstop:
        variables["filter"]["maxStopsCount"] = 0

    query = _RETURN if return_date else _ONEWAY
    out = []
    for it in _post(query, variables):
        try:
            price_num = int(float(it["price"]["amount"]))
        except (KeyError, TypeError, ValueError):
            continue
        sectors = ([it["outbound"], it["inbound"]] if return_date
                   else [it.get("sector")])
        out.append(_row(price_num, currency, sectors))

    out.sort(key=lambda f: f["price_num"])
    return out
