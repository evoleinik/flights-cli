"""Adapter over fast_flights 3.x — returns normalized flight dicts.

The library's API broke between 2.x (HTML class-name scrape) and 3.x
(parses Google's embedded JSON). Keep that surface in ONE place so cli.py
and scan.py stay thin and there's a single file to fix when Google's
payload shape moves again.

We read Google's payload here rather than calling `get_flights`, because
fast_flights 3.0.2 mishandles four payload shapes Google really does return:

  * `payload[3]` itself is None (zero itineraries). The library guards
    `payload[3][0]`, one level too deep, so a legitimately empty result
    raises TypeError instead of returning [].
  * the `script.ds:1` block carries no `data:` key at all (captcha page,
    consent wall, shape change). `js.split("data:", 1)[1]` then IndexErrors.
  * a leg's time pair has its trailing zero dropped, so 16:00 is `[16]`.
    Unpacking it as `h, mi` blanked the time on every on-the-hour departure.
  * one itinerary in the list carries an empty price (`k[1][0]` is `[]`).
    The library reads `k[1][0][1]` unguarded, so a single unpriced result
    throws away every priced result beside it. On MOW-CNX that was 1 entry
    in 8 taking the other 7 with it, on half the dates in the window.

The first three used to surface as a generic exception, which callers could only
render as "no flights" — the silent-failure mode that made an unreadable
route look like an empty one. Now an empty result returns [], an unreadable
page raises UnreadableResponse, and an unpriced itinerary is skipped alone.

Normalized flight dict keys:
    price       e.g. "SGD 308"  (display string)
    price_num   int             (sort/compare; 999999 if unknown)
    airline     str             (comma-joined if multiple carriers)
    stops       int             (0 = nonstop)
    duration    str             e.g. "3 hr 5 min" (total, incl. layovers)
    departure   str             e.g. "8:20 AM on Wed, Jul 1" (first leg)
    arrival     str             (last leg)
"""

import json
from datetime import datetime

from fast_flights import FlightQuery, Passengers, create_query
from fast_flights.exceptions import FlightsNotFound
from fast_flights.fetcher import fetch_flights_html
from selectolax.lexbor import LexborHTMLParser


class UnreadableResponse(RuntimeError):
    """Google returned a page we could not read — NOT proof the route is empty."""


def _itineraries(html):
    """Google's HTML -> raw itinerary entries. [] means genuinely no flights."""
    node = LexborHTMLParser(html).css_first(r"script.ds\:1")
    if node is None:
        raise UnreadableResponse("no script.ds:1 block (captcha or consent wall?)")

    _, sep, tail = node.text().partition("data:")
    if not sep:
        raise UnreadableResponse("script.ds:1 carries no `data:` payload")

    try:
        payload = json.loads(tail.rsplit(",", 1)[0])
    except ValueError as e:
        raise UnreadableResponse(f"`data:` payload is not JSON: {e}") from e

    try:
        bucket = payload[3]
    except (IndexError, TypeError) as e:
        raise UnreadableResponse(f"payload has no results slot: {e}") from e

    # No itineraries at all. The library checks payload[3][0], one level too deep.
    if bucket is None or bucket[0] is None:
        return []
    return bucket[0]


# Index map into Google's payload, mirrored from fast_flights' parser.
_PRICE = lambda k: k[1][0][1]        # entry -> price
_LEGS = lambda k: k[0][2]            # entry -> list of legs
_AIRLINES = lambda k: k[0][1]        # entry -> list of carrier names
_DEP, _ARR = (20, 8), (21, 10)       # leg -> (date index, time index)
_DUR = 11                            # leg -> flight minutes


def _dt(leg, which):
    """One leg's departure or arrival as a datetime, or None.

    Google drops trailing zeros from the time pair, so 16:00 arrives as [16]
    rather than [16, 0]. Unpacking it blindly left the time blank on every
    on-the-hour departure.
    """
    try:
        y, mo, d = leg[which[0]]
        time = list(leg[which[1]]) + [0, 0]
        return datetime(y, mo, d, time[0], time[1])
    except (IndexError, TypeError, ValueError):
        return None


def _fmt_dt(leg, which):
    dt = _dt(leg, which)
    return dt.strftime("%-I:%M %p on %a, %b %-d") if dt else ""


def _fmt_dur(minutes):
    if not minutes or minutes < 0:
        return ""
    h, m = divmod(int(minutes), 60)
    return f"{h} hr {m} min" if h else f"{m} min"


def _total_minutes(legs):
    """Total trip time: sum of flight legs + layovers between them.

    Per-leg duration is true flight time (tz-correct). Layovers are computed
    at the connecting airport, where both times share a tz.
    """
    if not legs:
        return 0
    total = sum((l[_DUR] or 0) for l in legs)
    for a, b in zip(legs, legs[1:]):
        arr, dep = _dt(a, _ARR), _dt(b, _DEP)
        if arr and dep:
            total += max(0, int((dep - arr).total_seconds() // 60))
    return total


def _row(entry, currency):
    """One raw itinerary -> normalized dict, or None if it carries no price."""
    try:
        price_num = int(_PRICE(entry))
    except (IndexError, TypeError, ValueError):
        # Google mixes in unpriced entries. Skip that one, keep the rest.
        return None

    legs = _LEGS(entry) or []
    airlines = _AIRLINES(entry) or []
    return {
        "price": f"{currency} {price_num}".strip() if currency else str(price_num),
        "price_num": price_num,
        "airline": ", ".join(airlines),
        "stops": max(0, len(legs) - 1),
        "duration": _fmt_dur(_total_minutes(legs)),
        "departure": _fmt_dt(legs[0], _DEP) if legs else "",
        "arrival": _fmt_dt(legs[-1], _ARR) if legs else "",
    }


def _search_once(origin, dest, dep_date, return_date, currency, max_stops):
    """One Google Flights query -> normalized flight dicts (possibly [])."""
    queries = [FlightQuery(date=dep_date, from_airport=origin, to_airport=dest)]
    trip = "one-way"
    if return_date:
        queries.append(FlightQuery(date=return_date, from_airport=dest, to_airport=origin))
        trip = "round-trip"

    q = create_query(
        flights=queries,
        trip=trip,
        seat="economy",
        passengers=Passengers(adults=1),
        currency=currency,
        max_stops=max_stops,
    )

    try:
        entries = _itineraries(fetch_flights_html(q))
    except FlightsNotFound:
        return []

    return [row for row in (_row(e, currency) for e in entries) if row]


def search(origin, dest, dep_date, return_date=None, currency="USD", nonstop=False):
    """Search one route/date. Returns normalized flight dicts (possibly []).

    Google's unconstrained (all-stops) payload omits the nonstop bucket, so an
    all-stops search would silently hide direct flights. When stops are
    unconstrained we therefore also fetch the nonstop bucket and merge it in
    (deduped). Network/parse errors propagate to the caller.
    """
    rows = _search_once(origin, dest, dep_date, return_date, currency,
                        max_stops=0 if nonstop else None)
    if nonstop:
        return rows

    # The nonstop bucket is a bonus pass. If only that one is unreadable, keep
    # what the all-stops pass already found rather than failing the whole date.
    try:
        nonstop_rows = _search_once(origin, dest, dep_date, return_date, currency, max_stops=0)
    except UnreadableResponse:
        return rows
    seen = set()
    merged = []
    for f in nonstop_rows + rows:  # nonstop first so it survives dedup
        k = (f["price_num"], f["stops"], f["departure"], f["arrival"], f["airline"])
        if k in seen:
            continue
        seen.add(k)
        merged.append(f)
    return merged
