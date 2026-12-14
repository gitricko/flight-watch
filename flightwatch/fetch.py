"""Fetch layer: `fetch(watch) -> PricePoint[]`.

The public Google Flights web app sits behind a consent wall and its XHR is
unofficial, so this transport uses the documented-ish `q=` natural-language
search URL on www.google.com/travel/flights with a `SOCS` consent cookie, and
parses the embedded `AF_initDataCallback` payload the page itself returns. It is
read-only, needs no account, and returns structured (day x cabin x stops) fare
data for a requested departure day.

SHIPPED STRATEGY: per-day queries (decision D2's fallback). A single Google
query returns the itineraries for ONE departure day only - there is no
multi-day grid in the unofficial HTTP payload (verified: the `/travel/explore`
endpoint returns no fare grid over plain HTTP, and the date-range `q=` form
still returns a single day's itineraries). So `fetch` loops the watch's rolling
window, one request per departure day, and aggregates each day's cheapest fare
per (cabin, stop_count). It is slower than a grid but robust, and it is exactly
the shape the spec allows. See README.md, "Fetch layer".

The interface is deliberately `fetch(watch) -> list[PricePoint]` so the
headless-Chromium fallback (decision D1) can be registered as another transport
without touching any caller.
"""

from __future__ import annotations

import datetime as _dt
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from itertools import pairwise
from typing import Any, Callable, Iterable

from .prices import PricePoint, utcnow_iso
from .watch import StopPolicy, Watch

GOOGLE_FLIGHTS_URL = "https://www.google.com/travel/flights"
UA = (
    "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
CONSENT_COOKIE = "SOCS=CAI"

DEFAULT_TIMEOUT_SECONDS = 30.0

# The Google Flights endpoint is unofficial, so a single request occasionally
# comes back missing the expected payload without saying anything is wrong. A
# per-day retry with a short exponential backoff absorbs those rare answers.
MAX_DAY_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 1.0
DEFAULT_DAYS_PER_RUN = 14

Transport = Callable[[str, float], str]

_TRANSPORTS: dict[str, Transport] = {}


class FetchError(RuntimeError):
    """The source could not be read, or returned something unusable."""


class NoFaresError(FetchError):
    """The source answered structurally, but has no fares for that day.

    Google replies to a day with no matching departures (for example "today",
    which is already departing) with a compact per-day price grid instead of an
    itinerary list. That is a healthy, well-formed response - it is not an
    outage - so it is a distinct exception the poller can treat as an empty day
    instead of a failure. The grid it carries is kept for the canary: seeing it
    proves the endpoint still answers with structured fare data.
    """

    def __init__(self, day: str, detail: str, price_grid: tuple | None = None):
        super().__init__(f"{day}: {detail}")
        self.day = day
        self.price_grid = price_grid or ()


def register_transport(name: str, fn: Transport) -> None:
    """Register a fetch transport by name.

    The headless-Chromium fallback registers here (for example
    `register_transport("chromium", chromium_fetch)`) and a watch selects it
    with `transport: chromium`. Callers keep calling `fetch(watch)`.
    """
    _TRANSPORTS[name] = fn


def http_transport(url: str, timeout: float) -> str:
    """Read a URL over HTTP with a browser-ish UA and the consent cookie.

    Every live network probe goes through here, and every call site passes an
    explicit timeout, so no probe can hang unbounded.
    """
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
            "Cookie": CONSENT_COOKIE,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    charset = resp.headers.get_content_charset() or "utf-8"
    return raw.decode(charset, errors="replace")


register_transport("http_json", http_transport)


# --- query construction ------------------------------------------------------


def _trip_phrase(watch: Watch) -> str:
    if watch.trip == "roundtrip":
        return "roundtrip flights"
    return "oneway flights"


def _stop_phrase(watch: Watch) -> str:
    if watch.stop_policy.max_stops == 0:
        return "nonstop"
    return ""


def _build_query(watch: Watch, departure_date: str) -> str:
    """The natural-language Google Flights query for one departure day."""
    parts = [_trip_phrase(watch), "from", watch.origin, "to", watch.destination]
    if watch.trip == "roundtrip":
        parts += ["from", departure_date, "to", _return_date_for(watch, departure_date)]
    else:
        parts += ["on", departure_date]
    stop = _stop_phrase(watch)
    if stop:
        parts.append(stop)
    cabin = watch.cabin_phrases()[0]
    if cabin:
        parts.append(cabin)
    if watch.airlines:
        parts.append("on " + " ".join(watch.airlines))
    return " ".join(p for p in parts if p)


def _return_date_for(watch: Watch, departure_date: str) -> str:
    """Return day for a round-trip watch: departure + the default min stay."""
    d = _dt.date.fromisoformat(departure_date)
    stay = watch.min_stay_days or watch.return_flexibility_days[0] or 7
    return (d + _dt.timedelta(days=stay)).isoformat()


def _sleep_between_retries(seconds: float, timeout: float) -> None:
    """Sleep between retries, never longer than the probe timeout allows."""
    time.sleep(min(seconds, timeout))


def _build_url(watch: Watch, departure_date: str, currency: str) -> str:
    params = {
        "q": _build_query(watch, departure_date),
        "curr": currency,
        "hl": "en",
        "gl": "us",
    }
    return GOOGLE_FLIGHTS_URL + "?" + urllib.parse.urlencode(params)


# --- response parsing --------------------------------------------------------


_DATACHUNK_RE = re.compile(
    r"AF_initDataCallback\(\{key:\s*'([^']+)',\s*hash:\s*'[^']*',\s*data:(.*?)\}\);",
    re.S,
)


def _extract_chunk(html: str, key: str) -> str:
    for match in _DATACHUNK_RE.finditer(html):
        if match.group(1) == key:
            return match.group(2)
    raise FetchError(f"no {key!r} payload in the Google Flights response")


def _parse_js_array(text: str) -> Any:
    """Parse the JS-array literal Google embeds, without evaluating it.

    The payload is a JSON-ish array of arrays with `null`, numbers, strings and
    nested lists - no function calls and no identifiers - so a plain
    recursive-descent parse is used here instead of `eval`. Google appends a
    `, sideChannel: {}` trailer to some chunks; that is dropped before parsing.
    """
    body = text.strip()
    marker = body.rfind(", sideChannel:")
    if marker != -1 and body[marker + 1 :].strip().startswith("sideChannel:"):
        body = body[:marker].rstrip().rstrip(",")
    return _JSValue(body).parse()


class _JSValue:
    """Minimal JSON-with-null parser over the chunk text."""

    def __init__(self, text: str):
        self.s = text
        self.i = 0

    def parse(self) -> Any:
        self._ws()
        value = self._value()
        self._ws()
        if self.i != len(self.s):
            raise FetchError("trailing content in the Google payload")
        return value

    def _ws(self) -> None:
        while self.i < len(self.s) and self.s[self.i] in " \t\r\n":
            self.i += 1

    def _value(self) -> Any:
        if self.i >= len(self.s):
            raise FetchError("unexpected end of the Google payload")
        ch = self.s[self.i]
        if ch == "[":
            return self._list()
        if ch == "{":
            return self._object()
        if ch in "\"'":
            return self._string()
        return self._literal()

    def _list(self) -> list:
        self.i += 1  # [
        out: list = []
        self._ws()
        if self.i < len(self.s) and self.s[self.i] == "]":
            self.i += 1
            return out
        while True:
            self._ws()
            out.append(self._value())
            self._ws()
            if self.i >= len(self.s):
                raise FetchError("unterminated array in the Google payload")
            ch = self.s[self.i]
            self.i += 1
            if ch == "]":
                return out
            if ch != ",":
                raise FetchError(f"expected ',' or ']' in array, found {ch!r}")

    def _object(self) -> dict:
        self.i += 1  # {
        out: dict = {}
        self._ws()
        if self.i < len(self.s) and self.s[self.i] == "}":
            self.i += 1
            return out
        while True:
            self._ws()
            key = self._value()
            self._ws()
            if self.i >= len(self.s) or self.s[self.i] != ":":
                raise FetchError("expected ':' in object")
            self.i += 1
            self._ws()
            out[key if isinstance(key, str) else str(key)] = self._value()
            self._ws()
            if self.i >= len(self.s):
                raise FetchError("unterminated object in the Google payload")
            ch = self.s[self.i]
            self.i += 1
            if ch == "}":
                return out
            if ch != ",":
                raise FetchError(f"expected ',' or '}}' in object, found {ch!r}")

    def _string(self) -> str:
        quote = self.s[self.i]
        self.i += 1
        out: list[str] = []
        while self.i < len(self.s):
            ch = self.s[self.i]
            if ch == "\\":
                self.i += 1
                if self.i >= len(self.s):
                    break
                esc = self.s[self.i]
                mapped = {
                    "n": "\n",
                    "t": "\t",
                    "r": "\r",
                    "b": "\b",
                    "f": "\f",
                    '"': '"',
                    "'": "'",
                    "\\": "\\",
                    "/": "/",
                }.get(esc)
                if mapped is not None:
                    out.append(mapped)
                elif esc == "u":
                    hexits = self.s[self.i + 1 : self.i + 5]
                    out.append(chr(int(hexits, 16)))
                    self.i += 4
                else:
                    out.append(esc)
                self.i += 1
                continue
            if ch == quote:
                self.i += 1
                return "".join(out)
            out.append(ch)
            self.i += 1
        raise FetchError("unterminated string in the Google payload")

    def _literal(self) -> Any:
        start = self.i
        while self.i < len(self.s) and self.s[self.i] not in ",]}:":
            self.i += 1
        token = self.s[start : self.i].strip()
        if token in ("null", "None"):
            return None
        if token == "true":
            return True
        if token == "false":
            return False
        try:
            return int(token)
        except ValueError:
            pass
        try:
            return float(token)
        except ValueError:
            pass
        raise FetchError(f"unrecognised token in the Google payload: {token!r}")


# --- itinerary extraction ----------------------------------------------------

# A flight leg is a 28-ish element array whose first entries are
# [..., null, null, origin, origin_name, dest, dest_name, ...]. We walk the
# parsed structure and pull out the itinerary records by shape rather than by
# absolute index, so a schema drift in an unrelated field cannot shift the parse.

_LEG_ORIGIN_IDX = 3
_LEG_DEST_IDX = 6
_ITIN_LEGS_IDX = 2


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return None


_LEG_AIRLINE_IDX = 22


def _is_carrier_code(code: Any) -> bool:
    """True when `code` is shaped like an IATA carrier code: 1-3 uppercase
    alphanumerics carrying at least one letter (`TP`, `9C`, `B6`, `SQ`).

    The alpha-only test this replaced made the whole extraction reject every
    leg flown by an alphanumeric-coded carrier - Spring Airlines (9C) and
    JetBlue (B6) included - so a payload that does carry the identity
    surfaced as `Unknown` / `?` in the report. At least one letter keeps the
    shape test from mistaking a bare number or a pure airport code for a
    carrier.
    """
    return (
        isinstance(code, str)
        and 1 <= len(code) <= 3
        and code.isalnum()
        and code.isupper()
        and any(ch.isalpha() for ch in code)
    )


def _carrier_from_leg(leg: Any) -> str:
    """The marketing airline code of one leg, e.g. `TP`.

    A leg carries its airline as `[code, flight_number, codeshare, name]`; the
    slot is located by shape, and a marketing (non-codeshare) entry is
    preferred because the operating carrier element sits in a different slot.
    """
    if not isinstance(leg, list):
        return ""
    candidates: list[list] = [
        element
        for element in leg
        if isinstance(element, list)
        and len(element) >= 2
        and isinstance(element[0], str)
        and _is_carrier_code(element[0])
        and len(element[0]) <= 3
        and isinstance(element[1], str)
    ]
    # `[code, flight_number, None, name]` is the marketing airline; a codeshare
    # leg carries the same shape with a real third element, so prefer the one
    # whose third slot is empty.
    for element in candidates:
        if len(element) >= 4 and element[2] is None:
            return element[0]
    if candidates:
        return candidates[0][0]
    _ = _LEG_AIRLINE_IDX
    return ""


def _leg_endpoints(leg: Any) -> tuple[str, str] | None:
    if not isinstance(leg, list) or len(leg) <= _LEG_DEST_IDX:
        return None
    origin, dest = leg[_LEG_ORIGIN_IDX], leg[_LEG_DEST_IDX]
    if isinstance(origin, str) and isinstance(dest, str):
        return origin, dest
    return None


def _leg_date(leg: Any) -> str:
    for element in leg if isinstance(leg, list) else []:
        if (
            isinstance(element, list)
            and len(element) == 3
            and all(isinstance(x, int) for x in element)
            and 2000 < element[0] < 2100
        ):
            return "%04d-%02d-%02d" % (element[0], element[1], element[2])
    return ""


def _leg_clock(leg: Any) -> tuple[str, str, str] | None:
    """(departure date, departs-at, arrives-at) of one leg, or None.

    A leg carries its local schedule as three-integer `[YYYY, MM, DD]` date
    arrays (departure first, then arrival) and two-element `[HH, MM]` clock
    arrays (departure first, then arrival). Return-leg verification reads
    these to prove the return day and to compute stopover times, so the
    schedule slots are located by their shape rather than by a bare index.

    The two arrays are paired positionally: clock i belongs to date i. A leg
    whose arrival clock sits in a `null` slot (Google serves some 1-stop
    records that way) carries no exact arrival and yields None - callers
    reject the connection rather than estimate it from the block time.
    """
    if not isinstance(leg, list):
        return None

    def _is_date(el: Any) -> bool:
        return (
            isinstance(el, list)
            and len(el) == 3
            and all(isinstance(x, int) and not isinstance(x, bool) for x in el)
            and 2000 < el[0] < 2100
        )

    def _is_clock(el: Any) -> bool:
        return (
            isinstance(el, list)
            and len(el) == 2
            and all(isinstance(x, int) and not isinstance(x, bool) for x in el)
            and 0 <= el[0] < 24
            and 0 <= el[1] < 60
        )

    def _date_str(el: Any) -> str:
        return "%04d-%02d-%02d" % (el[0], el[1], el[2])

    def _clock_str(el: Any) -> str:
        return "%02d:%02d" % (el[0], el[1])

    # The schedule slots sit at fixed positions across the recorded live
    # payload generations: departure clock at 8, arrival clock at 10, and the
    # departure/arrival dates at 20/21. Reading them by position keeps an
    # unrelated `[HH, MM]`-shaped field elsewhere in the leg from shifting the
    # pairing. When a leg does not carry that layout (an older recorded shape
    # packs the same slots at different positions), fall back to the
    # shape-based reading: the first two date-shaped arrays and the first two
    # clock-shaped arrays, paired positionally.
    if len(leg) > 21 and _is_date(leg[20]) and _is_date(leg[21]) and _is_clock(leg[8]) and _is_clock(leg[10]):
        return _date_str(leg[20]), _clock_str(leg[8]), _clock_str(leg[10])
    dates = [el for el in leg if _is_date(el)]
    clocks = [el for el in leg if _is_clock(el)]
    if len(dates) < 2 or len(clocks) < 2:
        return None
    return _date_str(dates[0]), _clock_str(clocks[0]), _clock_str(clocks[1])


def _leg_block_minutes(leg: Any) -> int | None:
    """Block time of one leg in minutes, or None when the leg carries none.

    A leg's schedule block is a `[HH, MM]` array followed by the same time
    repeated as a plain minute count; the minute total is the first plain
    integer between the schedule arrays, so the duration is read exactly
    instead of being estimated. (A bare 0 here - an unknown duration - is
    kept distinct from a missing one: return-leg checks reject rather than
    estimate.)

    The slot is located by leg position, not by scanning: the departure clock
    sits at slot 8 and the block-minute count at slot 11 across every
    recorded payload generation (the layouts that place a plain flag integer
    between the clocks carry the block count at a different position, so a
    "first integer after the clocks" scan misreads them). When the leg does
    not carry the standard layout, the shape-based scan is the fallback.
    """
    if not isinstance(leg, list):
        return None

    def _is_clock(el: Any) -> bool:
        return (
            isinstance(el, list)
            and len(el) == 2
            and all(isinstance(x, int) and not isinstance(x, bool) for x in el)
            and 0 <= el[0] < 24
            and 0 <= el[1] < 60
        )

    # Standard layout: departure clock at 8, block-minute count at 11.
    if len(leg) > 11 and _is_clock(leg[8]) and not isinstance(leg[11], bool):
        minutes = _as_int(leg[11])
        if minutes is not None and 0 <= minutes < 3000:
            return minutes
    # Fallback: the first plain integer after the schedule arrays, skipping
    # every array and boolean slot so a flag integer can never be mistaken
    # for the block time.
    seen_clock = False
    for idx, element in enumerate(leg):
        if isinstance(element, list):
            if _is_clock(element):
                seen_clock = True
            continue
        if isinstance(element, bool):
            continue
        if idx == 0:
            continue
        if seen_clock:
            minutes = _as_int(element)
            if minutes is not None and 0 <= minutes < 3000:
                return minutes
    return None


def _leg_duration(leg: Any) -> int:
    """Block time of one leg, in minutes, from its duration slot."""
    if not isinstance(leg, list):
        return 0
    for idx, element in enumerate(leg):
        minutes = _as_int(element)
        if minutes is not None and 0 < minutes < 3000:
            # The first plain integer in a leg is its block time; later ints
            # are flags, so the first match is the right one.
            _ = idx
            return minutes
    return 0


def _walk(node: Any, out: list[tuple[Any, Any]]) -> None:
    """Collect (itinerary, price) pairs by their structural shape.

    An itinerary record ends with `...,"<slice-id>",[[..]],1,null,null,[...]],
    [[null, price], "<token>"], ...`. We match on that trailing price pair and
    take the preceding list as the itinerary, which keeps the parse stable
    against Google's field reordering.
    """
    if isinstance(node, list):
        for idx, child in enumerate(node):
            if (
                isinstance(child, list)
                and len(child) >= 2
                and isinstance(child[0], list)
                and len(child[0]) == 2
                and child[0][0] is None
            ):
                price = _as_int(child[0][1])
                if price is not None and price > 0 and idx > 0:
                    # The stored pair is (itinerary, price-in-currency-units).
                    # Conversion to cents happens in _pricepoint, not here, so
                    # the walk stays unit-agnostic and the selection below
                    # compares like-for-like.
                    itin = node[idx - 1]
                    if isinstance(itin, list) and len(itin) > 20:
                        out.append((itin, price))
            _walk(child, out)
        return
    if isinstance(node, dict):
        for child in node.values():
            _walk(child, out)


def _itineraries(payload: Any) -> list[tuple[Any, int]]:
    found: list[tuple[Any, Any]] = []
    _walk(payload, found)
    return [(itin, price) for itin, price in found]


def _price_grid(payload: Any) -> list[tuple[str, int]]:
    """The compact per-day grid Google serves when a day has no departures.

    Shape: `[["YYYY-MM-DD", null, [[null, price], "token"], ...], ...]` - one
    entry per candidate day, carrying only that day's cheapest fare. It proves
    the endpoint is alive and priced, but it has no stop-count or cabin
    dimension, so it is evidence for the canary, never a store row.
    """
    grid: set[tuple[str, int]] = set()
    _collect_price_grid(payload, grid)
    return sorted(grid)


def _collect_price_grid(node: Any, grid: set[tuple[str, int]]) -> None:
    """Walk the payload and record every `[day, ..., [price, token]]` grid cell.

    Module-level recursion keeps the day-cell shape check free of any closure
    capture, so it is robust against the package's attribute shadowing of
    `re` and `fetch`.
    """
    import re as _re

    if isinstance(node, dict):
        for child in node.values():
            _collect_price_grid(child, grid)
        return
    if not isinstance(node, list):
        return
    day = node[0] if node else None
    if (
        isinstance(day, str)
        and _re.match(r"^\d{4}-\d{2}-\d{2}$", day)
        and len(node) >= 3
        and isinstance(node[2], list)
        and len(node[2]) >= 2
        and isinstance(node[2][0], list)
        and len(node[2][0]) == 2
        and node[2][0][0] is None
    ):
        price = _as_int(node[2][0][1])
        if price is not None and price > 0:
            grid.add((day, price))
        return
    for child in node:
        _collect_price_grid(child, grid)


def _itinerary_departure_date(itin: Any) -> str:
    """The itinerary's departure date, taken from its first leg."""
    legs = _itinerary_legs(itin)
    if not legs:
        return ""
    return _leg_date(legs[0])


def _itinerary_legs(itin: Any) -> list[Any]:
    """The leg arrays of an itinerary.

    An itinerary record holds its flight legs at a fixed slot, and a leg is a
    flat list whose 4th and 7th entries are the origin and destination airport
    codes. The slot is found by shape rather than by trusting a bare index, so
    an added field elsewhere in the itinerary cannot shift the parse.
    """
    if not isinstance(itin, list):
        return []
    candidates = [
        element
        for element in itin
        if isinstance(element, list)
        and element
        and all(isinstance(leg, list) for leg in element)
        and all(_leg_endpoints(leg) is not None for leg in element)
    ]
    if candidates:
        # Prefer the first candidate that actually looks like a legs list.
        return candidates[0]
    if _leg_endpoints(itin) is not None:
        return [itin]
    return []


def _itinerary_stop_count(itin: Any) -> int:
    return max(0, len(_itinerary_legs(itin)) - 1)


def _outbound_stop_count(itin: Any, watch: Watch) -> int:
    """Stop count of the OUTBOUND selection only.

    For one-way watches every leg is the outbound, so the whole-record count
    is right. A round-trip record that carries return legs (a payload that
    serves both directions in one answer) must not have its return stops
    counted against the outbound's stop policy - the captain's max-stops cap
    applies per direction. When the record carries only outbound legs (the
    live round-trip initial-query shape), this equals the whole-record count.
    """
    if watch.trip != "roundtrip":
        return _itinerary_stop_count(itin)
    out = _itinerary_outbound_legs(itin, watch)
    if out:
        return max(0, len(out) - 1)
    return _itinerary_stop_count(itin)


def _itinerary_carrier(itin: Any) -> str:
    legs = _itinerary_legs(itin)
    if not legs:
        return ""
    return _carrier_from_leg(legs[0])


def _itinerary_duration(itin: Any) -> int:
    legs = _itinerary_legs(itin)
    if not legs:
        return 0
    return sum(_leg_duration(leg) for leg in legs)


def _itinerary_return_date(itin: Any, watch: Watch) -> str:
    legs = _itinerary_legs(itin)
    if watch.trip != "roundtrip" or len(legs) < 2:
        return ""
    for leg in reversed(legs):
        if _leg_endpoints(leg) == (watch.destination, watch.origin):
            return _leg_date(leg)
    # The record carries no destination -> origin leg (the live round-trip
    # initial-query shape serves outbound selections only): there is no
    # return date to report. Falling back to the last leg's date would echo
    # the departure date, passing the min-stay check as a 0-day stay and
    # hiding the fare from downstream return-leg verification.
    return ""


@dataclass(frozen=True)
class LegInfo:
    """One flight leg of an itinerary, parsed for return-leg verification."""

    origin: str
    destination: str
    date: str            # YYYY-MM-DD the leg departs (local)
    depart_time: str     # HH:MM local departure, "" when the payload lacks it
    arrive_time: str     # HH:MM local arrival, "" when the payload lacks it
    duration_minutes: int
    carrier: str         # marketing carrier code, e.g. "LH"
    flight_number: str   # e.g. "492"
    carrier_name: str = ""  # payload's carrier name, e.g. "Lufthansa"; "" when absent

    @property
    def label(self) -> str:
        if self.carrier and self.flight_number:
            return f"{self.carrier} {self.flight_number}"
        return self.carrier or self.flight_number or "?"


def _leg_flight_number(leg: Any) -> str:
    """The marketing flight number of one leg, e.g. `492`."""
    if not isinstance(leg, list):
        return ""
    for element in leg:
        if (
            isinstance(element, list)
            and len(element) >= 2
            and _is_carrier_code(element[0])
            and isinstance(element[1], str)
            and element[1].isdigit()
        ):
            return element[1]
    return ""


def _leg_carrier_name(leg: Any) -> str:
    """The payload's marketing carrier name for one leg, e.g. `Lufthansa`.

    Read from the same `[code, flight_number, codeshare, name]` element
    `_carrier_from_leg` resolves: the entry whose third (codeshare) slot is
    empty is the marketing carrier, and its fourth element is the name.
    Empty when extraction cannot confirm a name - callers fall back to the
    code, never an invented name."""
    if not isinstance(leg, list):
        return ""
    candidates: list[list] = [
        element
        for element in leg
        if isinstance(element, list)
        and len(element) >= 2
        and _is_carrier_code(element[0])
        and isinstance(element[1], str)
    ]
    for element in candidates:
        if len(element) >= 4 and element[2] is None and isinstance(element[3], str) and element[3]:
            return element[3]
    return ""


def _leg_info(leg: Any) -> LegInfo | None:
    endpoints = _leg_endpoints(leg)
    if endpoints is None:
        return None
    schedule = _leg_clock(leg)
    duration = _leg_block_minutes(leg)
    if schedule:
        date, depart_time, arrive_time = schedule
    else:
        date, depart_time, arrive_time = _leg_date(leg), "", ""
    return LegInfo(
        origin=endpoints[0],
        destination=endpoints[1],
        date=date,
        depart_time=depart_time,
        arrive_time=arrive_time,
        duration_minutes=duration if duration is not None else 0,
        carrier=_carrier_from_leg(leg),
        flight_number=_leg_flight_number(leg),
        carrier_name=_leg_carrier_name(leg),
    )


def _itinerary_outbound_legs(itin: Any, watch: Watch) -> list[LegInfo]:
    """The legs flying origin -> destination (the outbound selection)."""
    out: list[LegInfo] = []
    for leg in _itinerary_legs(itin):
        info = _leg_info(leg)
        if info is None:
            return []
        out.append(info)
    if watch.trip == "roundtrip" and len(out) >= 2:
        # Split outbound from return at the first leg that departs FROM the
        # destination (the first backward hop); a record carrying both
        # directions holds exactly one contiguous run of forward legs first.
        for idx in range(1, len(out)):
            if out[idx].origin == watch.destination and out[idx - 1].destination == watch.destination:
                return out[:idx]
        return out
    return out


def _itinerary_return_legs(itin: Any, watch: Watch) -> list[LegInfo]:
    """The legs flying destination -> origin (the return selection).

    Returns an empty list when the record carries no return legs. Verified
    against the live payload on 2026-12: Google Flights' round-trip initial
    query serves outbound-selection itineraries only - every leg of every
    priced record departs on the outbound day; the return-leg selection lives
    behind a second page interaction that this HTTP transport never performs,
    and no payload field carries it. Callers must therefore treat an empty
    list as "return not verifiable", never as a nonstop or cheap return.
    """
    out: list[LegInfo] = []
    started = False
    for leg in _itinerary_legs(itin):
        info = _leg_info(leg)
        if info is None:
            return []
        if info.origin == watch.destination:
            started = True
        if started:
            out.append(info)
    return out


def layover_minutes_between_legs(legs: list[LegInfo]) -> int | None:
    """The longest connection time across consecutive legs, in minutes.

    A single leg has no connection and yields 0. With several legs any leg
    missing an exact arrival time, next departure time, or date makes the
    stopover unverifiable and the result is None - callers reject rather than
    estimate. Both endpoints are local wall-clock times, so the connection is
    `next departure datetime minus previous arrival datetime`; an arrival
    later in the day than the next departure means the connection crosses
    midnight (arrival rolls to the next day) and one more day is added.
    """
    if not legs:
        return None
    if len(legs) == 1:
        return 0
    worst = 0
    for prev, nxt in pairwise(legs):
        if not prev.date or not prev.arrive_time or not nxt.date or not nxt.depart_time:
            return None
        try:
            arr = _dt.datetime.strptime(f"{prev.date} {prev.arrive_time}", "%Y-%m-%d %H:%M")
            nxt_dep = _dt.datetime.strptime(f"{nxt.date} {nxt.depart_time}", "%Y-%m-%d %H:%M")
        except ValueError:
            return None
        gap = int((nxt_dep - arr).total_seconds() // 60)
        if gap < 0:
            gap += 24 * 60  # overnight connection at the stop airport
        worst = max(worst, gap)
    return worst


def _itinerary_id(itin: Any) -> str:
    """Google's opaque slice-id for the itinerary, when present."""
    for element in reversed(itin if isinstance(itin, list) else []):
        if isinstance(element, str) and 4 <= len(element) <= 12 and element.isalnum():
            return element
    return ""


# --- the public fetch interface ----------------------------------------------


def _to_cents(price_units: int) -> int:
    """Google returns fares in whole currency units (e.g. 1983 = EUR 1983).

    The store and every downstream comparison keep a single unit - cents, i.e.
    1/100 of a currency unit - so a unit price is multiplied by 100 on the way
    in. This is exact for the decimal currencies a watch uses (EUR, USD, GBP);
    the one non-decimal currency (JPY) would read 100x large, and watch #1 is
    EUR, so the generic rule is the documented one rather than a per-currency
    table. Keeping one unit everywhere is what makes "cheapest ever" and "%
    below the recent low" comparable across polls.
    """
    return int(price_units) * 100


def _pricepoint(
    watch: Watch,
    departure_date: str,
    stop_count: int,
    cabin: str,
    price_units: int,
    itin: Any,
    token: int = 0,
) -> PricePoint:
    return PricePoint(
        watch_id=watch.watch_id,
        departure_date=departure_date,
        stop_count=stop_count,
        cabin=cabin,
        price_cents=_to_cents(price_units),
        currency=watch.currency,
        captured_at=utcnow_iso(),
        carrier=_itinerary_carrier(itin),
        return_date=_itinerary_return_date(itin, watch),
        total_duration_minutes=_itinerary_duration(itin),
        source=watch.source,
        transport=watch.transport,
        # The itinerary_id slot doubles as the record's token within one
        # fetch_day answer when Google gives no slice-id, so a caller that
        # saw the raw records can re-look-up any point's record. It stays a
        # Google identifier otherwise, so store rows keep their meaning.
        itinerary_id=_itinerary_id(itin) or (f"tok-{token}" if token else ""),
    )


def _respects_stops(watch: Watch, stop_count: int) -> bool:
    policy: StopPolicy = watch.stop_policy
    return policy.accepts(stop_count)


def _accepts_stay(watch: Watch, departure_date: str, return_date: str) -> bool:
    """The min-stay floor: nothing shorter than min_stay_days is ever selected."""
    if not watch.min_stay_days or not return_date:
        return True
    d0 = _dt.date.fromisoformat(departure_date)
    d1 = _dt.date.fromisoformat(return_date)
    return (d1 - d0).days >= watch.min_stay_days


def fetch_day(
    watch: Watch,
    departure_date: str,
    transport: Transport | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> list[PricePoint]:
    """Fetch one departure day and return its cheapest fare per (cabin, stops).

    Raises NoFaresError when the day has no matching departures (the source is
    alive but empty), and FetchError when the source itself cannot be read.
    """
    fn = transport or _TRANSPORTS.get(watch.transport) or http_transport
    url = _build_url(watch, departure_date, watch.currency)
    try:
        html = fn(url, timeout)
    except urllib.error.URLError as exc:
        raise FetchError(f"{departure_date}: {exc}") from exc
    except TimeoutError as exc:
        raise FetchError(f"{departure_date}: timed out after {timeout}s") from exc
    if "consent.google.com" in html[:200000].lower() or "Before you continue" in html:
        raise FetchError(
            f"{departure_date}: Google returned the consent wall, not fares"
        )
    payload = _parse_js_array(_extract_chunk(html, "ds:1"))
    pairs = _itineraries(payload)
    if not pairs:
        grid = _price_grid(payload)
        raise NoFaresError(
            departure_date,
            "no itineraries in the response"
            + (f" (per-day grid present: {len(grid)} day(s))" if grid else ""),
            price_grid=tuple(grid),
        )

    best: dict[tuple[int, str], PricePoint] = {}
    best_records: dict[tuple[int, str], Any] = {}
    for token, (itin, price) in enumerate(pairs):
        stops = _outbound_stop_count(itin, watch)
        if not _respects_stops(watch, stops):
            continue
        cabin = watch.cabins[0] if watch.cabins else "economy"
        point = _pricepoint(watch, departure_date, stops, cabin, price, itin, token=token)
        return_date = point.return_date
        if not _accepts_stay(watch, departure_date, return_date):
            continue
        key = (stops, cabin)
        current = best.get(key)
        if current is None or point.price_cents < current.price_cents:
            best[key] = point
            best_records[key] = itin
    # Remember the winning record of each family so a caller (recrawl) can
    # re-parse the payload for both legs' flight numbers and exact layovers
    # without re-fetching. The cache is keyed by the point's identity and
    # holds only one fetch_day's winners.
    for point in best.values():
        _remember_day_record(watch.watch_id, departure_date, point, best_records[(point.stop_count, point.cabin)])
    return sorted(best.values(), key=lambda p: (p.stop_count, p.price_cents))


# The itinerary records behind the last fetch_day answer, keyed by
# (watch_id, departure_date, itinerary_id). Bounded to the most recent fetch
# so memory stays flat; recrawl consumes it right after each fetch_day call.
_DAY_RECORDS: dict[tuple[str, str, str], Any] = {}
_DAY_RECORDS_LIMIT = 128


def _remember_day_record(watch_id: str, departure_date: str, point: PricePoint, record: Any) -> None:
    key = (watch_id, departure_date, point.itinerary_id)
    _DAY_RECORDS[key] = record
    while len(_DAY_RECORDS) > _DAY_RECORDS_LIMIT:
        _DAY_RECORDS.pop(next(iter(_DAY_RECORDS)))


def fetch_day_record(watch_id: str, departure_date: str, itinerary_id: str) -> Any:
    """The raw itinerary record a fetch_day PricePoint was built from.

    Returns None when the record is not remembered (a different process, an
    evicted entry, or a point built elsewhere). Recrawl uses this to parse
    both legs of the round trip; the return value is the payload's own array
    structure, read through this module's leg helpers.
    """
    return _DAY_RECORDS.get((watch_id, departure_date, itinerary_id))


def cheapest_unit_price(payload: Any) -> int | None:
    """The minimum whole-unit price in a response, for canary sanity checks."""
    prices = [p for _, p in _itineraries(payload)]
    if not prices:
        return None
    return min(prices)


def cheapest_unit_price(payload: Any) -> int | None:
    """The minimum whole-unit price in a response, for canary sanity checks."""
    prices = [p for _, p in _itineraries(payload)]
    if not prices:
        return None
    return min(prices)


def fetch(
    watch: Watch,
    days: int | None = None,
    transport: Transport | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    today: _dt.date | None = None,
    progress: Callable[[str], None] | None = None,
) -> tuple[list[PricePoint], list[str]]:
    """Fetch the watch's rolling window, one request per departure day.

    Returns `(points, empty_days)`: the cheapest observed fare per
    (departure_date, stop_count, cabin) plus the days that had no matching
    departures (an empty day is normal - the source answered, it just had
    nothing to say). A day that errors out of the source is a FetchError and
    fails the run; a day with no fares is not.
    """
    window = watch.date_window.departure_dates(today)
    if days is not None:
        window = window[:days]
    points: list[PricePoint] = []
    empty_days: list[str] = []
    for date in window:
        if progress:
            progress(date)
        # The Google endpoint is unofficial and occasionally serves an answer
        # without the expected payload instead of an error status, so each day
        # is retried a few times with a short backoff before it counts as a
        # fetch error. NoFaresError (the source answered, just empty) is not
        # retried - it is a real, useful answer.
        attempts_left = MAX_DAY_ATTEMPTS
        backoff = RETRY_BACKOFF_SECONDS
        while True:
            try:
                points.extend(
                    fetch_day(watch, date, transport=transport, timeout=timeout)
                )
                break
            except NoFaresError:
                empty_days.append(date)
                break
            except FetchError as exc:
                attempts_left -= 1
                if attempts_left <= 0:
                    raise exc
                if progress:
                    progress(
                        f"{date}: {exc}; retrying "
                        f"({attempts_left} attempt(s) left)"
                    )
                _sleep_between_retries(backoff, timeout)
                backoff *= 2
    return points, empty_days


@dataclass(frozen=True)
class CanaryResult:
    """The canary's verdict: is the source alive and sane?"""

    alive: bool
    detail: str
    points: tuple[PricePoint, ...] = ()
    price_grid: tuple[tuple[str, int], ...] = ()


def canary_fetch(
    watch: Watch,
    transport: Transport | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    probe_days: int = 5,
) -> CanaryResult:
    """One representative fetch used to prove the source still answers.

    The canary is the R7/healthCheck discipline: a single structured, sane
    payload is the difference between a working source and a silent outage. It
    probes the first `probe_days` days of the rolling window; a day with fares
    proves the endpoint directly, and a day with a well-formed per-day grid
    proves it indirectly (the endpoint parsed, it simply had no itineraries).
    Only a response that is neither is a failure.
    """
    days = watch.date_window.departure_dates()[:probe_days]
    last_error = ""
    for date in days:
        try:
            points = fetch_day(watch, date, transport=transport, timeout=timeout)
        except NoFaresError as exc:
            if exc.price_grid:
                # Convert the grid's currency-unit prices to cents so the
                # canary evidence and the store share one price unit.
                grid_cents = [(d, _to_cents(u)) for d, u in exc.price_grid]
                return CanaryResult(
                    alive=True,
                    detail=f"{date}: no itineraries, but a structured per-day "
                    f"price grid answered ({len(grid_cents)} day(s))",
                    price_grid=tuple(grid_cents),
                )
            last_error = str(exc)
            continue
        except FetchError as exc:
            last_error = str(exc)
            continue
        if any(p.price_cents > 0 for p in points):
            return CanaryResult(
                alive=True,
                detail=f"{date}: {len(points)} priced fare(s)",
                points=tuple(points),
            )
        _ = cheapest_unit_price  # helper available for richer canary detail        last_error = f"{date}: priced fares all zero or absent"
    return CanaryResult(
        alive=False,
        detail=f"no probe day returned a sane payload: {last_error}",
    )