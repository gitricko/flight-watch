"""The fare guard: refuse Google's placeholder fares before they are stored.

WHAT THIS IS FOR
----------------
Google Flights does not carry real inventory for every far-future day it
quotes. The observed failure (FRA->SFO, Jan-Feb 2027 departure days): 15
consecutive days (2027-01-14, -15, and -19 .. -31) all carrying the SAME flat
price to the cent (EUR 360.00 = 36000 cents, TAP Air Portugal, 1 stop, the
LIS connection padded to about 14 hours). The fetch layer stored it verbatim,
the alert engine compared it against the real all-time low, and a placeholder
became a `NEW ALL-TIME LOW` alert - the captain was paged with a price that
cannot be booked. A live headless-Chromium cross-check of those exact days
returned no EUR 360 fare at all (real quotes EUR 433-600), and the captain has
live-verified the real near-term fares (EUR 493 TAP on Dec 6/7/10-13,
EUR 877, EUR 970) as genuine and bookable.

So the guard sits **between fetch and store**: a candidate fare that carries the
placeholder signature is refused before it is ever stored, so it can never be
an all-time low or page the captain. Nothing vanishes silently - every refusal
lands in the store's `quarantined_fares` table with the rule and the reason,
the poll prints a `fare guard:` line, and the summary headlines what was held
back.

THE RULES (exact, and reviewable)
---------------------------------------------------------------------------
RULE 1 - FAR-OUT FLAT PRICE RUN (the only reliable signature). A byte-identical
price - one carrier at one stop count - quoted on at least
`min_flat_run_days` DISTINCT departure days, each at least `far_future_days`
after ITS OWN capture date, is the placeholder signature Google prints for
days it has not loaded inventory for. This is what catches the 15-day
EUR 360 TAP block.

RULE 2 - CORROBORATION REQUIRED. A flat run alone is NOT enough to refuse.
The run must also carry an independent placeholder tell on its itineraries:
  (a) an IMPOSSIBLE duration - some run day quotes a duration below the
      route's minimum plausible duration (derived from the great-circle
      distance, or `min_duration_minutes` when set); or
  (b) INCONSISTENT durations - the run's days disagree about duration by
      more than the documented spread while the price is byte-identical.
If the flat run has NO such tell it is LEFT ALONE: a real far-out itinerary
can legitimately hold one price across many days (the byte-identical EUR 1369
United non-stop block, consistent 695-min durations, is real and stays).

RULE 3 - CONNECTION AND DURATION ARE CORROBORATING DETAIL ONLY. Neither
connection length, total duration, nor "the fare is too cheap" ever refuses a
fare on its own. A long layover is completely normal on a cheap fare: the
captain-verified EUR 493 TAP fare carries a 13h40m Lisbon connection, and the
EUR 877 / EUR 970 near-term fares both survive the guard. This module has NO
per-fare duration or layover drop rule - that is what the previous guard
attempt got wrong (it refused those exact real fares on connection length
alone).

SIBLING-PRICE BAND (documented extension of Rules 1+2)
------------------------------------------------------
A placeholder block does not always hold to the cent on every one of its
days: the observed EUR 360 block also quoted EUR 367 on one day, and EUR 523
/ 565 / 739 on others, all on the SAME TAP 1-stop itinerary shape. If only
byte-identical prices were excluded from the reads, the EUR 367 sibling would
survive and become the new all-time low - Rule 4 would fail in exactly the
way the previous attempt failed. So the guard's exclusion set is the
DOMINANT PRICE BAND of a placeholder family: when a family (carrier +
stop count) has one byte-identical price dominating `min_flat_run_days` or
more of its far-out days AND the family carries a Rule 2 tell, every far-out
price in that family up to `max_flat_spread`% above the dominant price joins
the exclusion set. `max_flat_spread` defaults to 20 (360*1.2 = 432 catches
the 367; the real United EUR 1369 band is NOT caught, because its family's
prices vary by 1369..1983 = 45%, far outside the band, and it carries no
duration tell).

RULE 4 - LEGACY ROWS ARE IGNORED AT READ TIME
--------------------------------------------
Rows captured before the guard existed are never rewritten (the store is
append-only). Instead the reads the captain sees - all-time low, recent low,
cheapest upcoming, and the alert engine's baselines - re-apply the guard's
signature test to the stored history and drop the excluded prices, so the
legacy EUR 360 block (and its 367 sibling) stop setting the all-time low.
This is the documented one-time backfill alternative: no backfill is needed
because the re-screen is cheap and repeatable.

WHY THE RUN-LENGTH THRESHOLD IS THE PRIMARY SAFETY RAIL
-------------------------------------------------------
The MVP's duration parse can under-report a genuine multi-leg fare's
duration (it reads a leg's first plain integer, so a real TAP fare can read
196 minutes instead of its full block time). Duration evidence is therefore
WEAKER than it looks, which is why `min_flat_run_days` (default 5) sits
ABOVE the longest genuine flat run observed (the real EUR 493/523/877 fares
held one price on at most 6 NEAR-TERM days, never on far-out days) and far
below the placeholder run (15 days, 45+ days out). The `far_future_days`
horizon (default 30) is what keeps the verified-real Dec 6..13 EUR 493 block
(8-15 days out at capture) out of the test entirely: it was captured NEAR-TERM,
not far out.

The bias: an omitted fare is safe (the next poll re-checks it); a false
all-time low is the dangerous outcome (it pages the captain with a lie). The
corroboration requirement and the run-length threshold are what keep that bias
from swallowing a real fare; every threshold is a number the captain can tune
per watch under `fare_guard:` (see README.md, "Fare guard").
"""

from __future__ import annotations

import datetime as _dt
import math
from dataclasses import dataclass
from typing import Iterable, Sequence

from .prices import PricePoint

# --- the constants the captain can tune, all documented in README.md ---------

# How many distinct far-out departure days at one byte-identical price make a
# run the placeholder signature. Default 5: the real EUR 493/877 fares held one
# price on at most 6 days, but those days were NEAR-TERM (8-15 days out at
# capture), so the far-out test never sees them; the EUR 360 placeholder held
# its price on 15 far-out days.
MIN_FLAT_RUN_DAYS = 5

# A far-out run only counts as the signature this many days after the row's
# OWN capture date. Default 30: the captain-verified real near-term fares
# (EUR 493 Dec 6..13, EUR 877 Dec 1, EUR 970 Dec 2) sit 1-15 days out, the
# EUR 360 placeholder block sits 45+ days out.
FAR_FUTURE_DAYS = 30

# Sibling-price band: when a family's placeholder run is confirmed, every far-
# out price in that family up to `max_flat_spread`% above the dominant price
# joins the exclusion set. Default 20: 360*1.2 = 432 catches the observed 367
# sibling; the genuine United EUR 1369 block's 1369..1983 spread (45%) and
# lack of any duration tell keep it far outside.
MAX_FLAT_SPREAD_PERCENT = 20

# How far apart a flat run's durations must disagree before the spread is
# corroborating evidence. A real itinerary keeps a tight duration band; a
# placeholder's rows do not.
DURATION_SPREAD_MINUTES = 60

# Great-circle lower bound: the fastest a commercial jet cruises, used to turn
# a route's distance into the shortest duration the route can physically have.
# Corroborating evidence only, never a drop rule.
DEFAULT_CRUISE_SPEED_KMH = 875.0

# Block-time overhead added to any flight: taxi out, climb, descent, taxi in.
DEFAULT_BLOCK_OVERHEAD_MINUTES = 40

# A stop is not free: land, taxi, deplane, board, take off again.
DEFAULT_STOP_OVERHEAD_MINUTES = 60

# The smallest duration any route can be given, used when the airport is not in
# the coordinate table so the corroborating check still means something.
UNROUTABLE_MIN_DURATION_MINUTES = 60

# Known airport coordinates (latitude, longitude) in decimal degrees. Not a
# full database: an unknown pair falls back to the conservative floor, so the
# default stays general and never route-specific magic.
_AIRPORT_COORDS: dict[str, tuple[float, float]] = {
    # Europe
    "FRA": (50.0333, 8.5706),
    "MUC": (48.3538, 11.7861),
    "BER": (52.3667, 13.5033),
    "CDG": (49.0097, 2.5479),
    "AMS": (52.3086, 4.7639),
    "LHR": (51.4700, -0.4543),
    "MAD": (40.4719, -3.5626),
    "BCN": (41.2974, 2.0838),
    "FCO": (41.8003, 12.2389),
    "ZRH": (47.4647, 8.5492),
    "VIE": (48.1103, 16.5697),
    "IST": (41.2753, 28.7519),
    "HEL": (60.3172, 24.9633),
    "KEF": (63.9850, -22.6056),
    # Asia-Pacific
    "SIN": (1.3644, 103.9915),
    "NRT": (35.7647, 140.3864),
    "HND": (35.5494, 139.7798),
    # Americas
    "SFO": (37.6188, -122.3750),
    "JFK": (40.6413, -73.7781),
    "LAX": (33.9416, -118.4085),
    "ORD": (41.9742, -87.9037),
    "SEA": (47.4502, -122.3088),
    "DFW": (32.8998, -97.0403),
    "ATL": (33.6407, -84.4277),
    "DTW": (42.2124, -83.3488),
    "CLT": (35.2144, -80.9473),
    "PDX": (45.5898, -122.5951),
    "IAH": (29.9902, -95.3368),
    # Middle East
    "DXB": (25.2532, 55.3657),
    "DOH": (25.2731, 51.6081),
}


@dataclass(frozen=True)
class FareGuard:
    """The guard's configuration, as carried on a watch.

    Every field defaults to 0, meaning "use the module default", so existing
    watch files keep working unchanged and the captain's knobs are opt-in:

    `min_flat_run_days`    distinct far-out days at one price that make a run
    `far_future_days`      horizon for the far-out test, per row
    `max_flat_spread`      sibling-price band percent (0 = module default)
    `min_duration_minutes` explicit duration floor overriding the derived one
    """

    min_flat_run_days: int = 0
    far_future_days: int = 0
    max_flat_spread: int = 0
    min_duration_minutes: int = 0

    def validate(self) -> None:
        for name in (
            "min_flat_run_days",
            "far_future_days",
            "max_flat_spread",
            "min_duration_minutes",
        ):
            if getattr(self, name) < 0:
                raise ValueError(f"fare_guard.{name} must be >= 0")

    def resolved(self) -> "FareGuard":
        """This config with every 0 fallback replaced by the module default."""
        return FareGuard(
            min_flat_run_days=self.min_flat_run_days or MIN_FLAT_RUN_DAYS,
            far_future_days=self.far_future_days or FAR_FUTURE_DAYS,
            max_flat_spread=self.max_flat_spread or MAX_FLAT_SPREAD_PERCENT,
            min_duration_minutes=self.min_duration_minutes,
        )


# --- geometry ---------------------------------------------------------------


def great_circle_km(origin: str, destination: str) -> float | None:
    """Great-circle distance between two airports, or None if unknown.

    Haversine over the known coordinates above. A missing pair returns None so
    the caller falls back to a conservative floor rather than inventing a
    distance.
    """
    a = _AIRPORT_COORDS.get((origin or "").upper())
    b = _AIRPORT_COORDS.get((destination or "").upper())
    if a is None or b is None:
        return None
    lat1, lon1 = math.radians(a[0]), math.radians(a[1])
    lat2, lon2 = math.radians(b[0]), math.radians(b[1])
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * 6371.0088 * math.asin(math.sqrt(h))


def min_duration_minutes(
    route: tuple[str, str],
    stops: int = 0,
    configured: int = 0,
) -> int:
    """The minimum plausible duration in minutes for a route at a stop count.

    Priority: an explicit `configured` floor wins; otherwise the route's
    great-circle lower bound is derived; an unplaceable route still gets
    UNROUTABLE_MIN_DURATION_MINUTES.
    """
    if configured > 0:
        return int(configured)
    distance = great_circle_km(*route)
    if distance is None:
        return UNROUTABLE_MIN_DURATION_MINUTES
    flight_minutes = distance / DEFAULT_CRUISE_SPEED_KMH * 60.0
    return int(
        math.ceil(
            flight_minutes
            + DEFAULT_BLOCK_OVERHEAD_MINUTES
            + max(0, int(stops)) * DEFAULT_STOP_OVERHEAD_MINUTES
        )
    )


# --- the verdict ------------------------------------------------------------


@dataclass(frozen=True)
class Rejection:
    """Why one candidate fare was refused, in words."""

    departure_date: str
    stop_count: int
    cabin: str
    price_cents: int
    currency: str
    rule: str
    detail: str
    carrier: str = ""

    def describe(self) -> str:
        return (
            f"{self.departure_date} {self.stop_count}-stop {self.cabin} "
            f"{self.price_cents / 100:.2f} {self.currency}"
            + (f" via {self.carrier}" if self.carrier else "")
            + f": {self.rule} - {self.detail}"
        )

    def to_dict(self) -> dict:
        return {
            "departure_date": self.departure_date,
            "stop_count": self.stop_count,
            "cabin": self.cabin,
            "price_cents": self.price_cents,
            "currency": self.currency,
            "rule": self.rule,
            "detail": self.detail,
            "carrier": self.carrier,
        }


@dataclass(frozen=True)
class Verdict:
    """The guard's answer for one poll: what is safe, and what was refused."""

    accepted: tuple[PricePoint, ...] = ()
    rejected: tuple[Rejection, ...] = ()

    @property
    def rejected_count(self) -> int:
        return len(self.rejected)


# --- helpers ----------------------------------------------------------------


def _day(value: str) -> _dt.date | None:
    try:
        return _dt.date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _capture_day(point: PricePoint) -> _dt.date | None:
    """The calendar day a row was captured on, from its ISO-8601 timestamp."""
    if not point.captured_at:
        return None
    text = point.captured_at.replace("Z", "+00:00")
    try:
        return _dt.datetime.fromisoformat(text).date()
    except ValueError:
        return None


def _is_far_future(point: PricePoint, horizon: int) -> bool:
    """Whether a row's departure is far enough out from its own capture date."""
    departure = _day(point.departure_date)
    captured = _capture_day(point)
    if departure is None or captured is None:
        return False
    return (departure - captured).days >= horizon


def _family_key(point: PricePoint) -> tuple[str, int, str]:
    """The itinerary family: one carrier at one stop count, one cabin."""
    return (point.carrier or "", point.stop_count, point.cabin)


def _far_out_families(
    points: Sequence[PricePoint], far_future_days: int
) -> dict[tuple[str, int, str], list[PricePoint]]:
    """The far-out rows, grouped by itinerary family.

    Only rows whose departure date is at least `far_future_days` after their
    own capture date are considered, so a late-arriving row is judged against
    when it was observed, not against the poll's clock.
    """
    out: dict[tuple[str, int, str], list[PricePoint]] = {}
    for point in points:
        if not _is_far_future(point, far_future_days):
            continue
        out.setdefault(_family_key(point), []).append(point)
    for rows in out.values():
        rows.sort(key=lambda p: p.departure_date)
    return out


def _impossible_durations(
    rows: Sequence[PricePoint], route: tuple[str, str], configured: int
) -> list[PricePoint]:
    """Rows whose duration is below the route's physical minimum.

    Corroborating evidence only, reported in a rejection's detail. NEVER a drop
    rule on its own: the parse can under-report a genuine multi-leg fare's
    duration, so a short duration alone proves nothing.
    """
    return [
        p
        for p in rows
        if 0 < p.total_duration_minutes
        < min_duration_minutes(route, p.stop_count, configured)
    ]


def _durations_disagree(rows: Sequence[PricePoint]) -> str | None:
    """Corroborating detail: the run's days disagree about duration."""
    durations = {p.total_duration_minutes for p in rows if p.total_duration_minutes > 0}
    if len(durations) <= 1:
        return None
    lo, hi = min(durations), max(durations)
    if hi - lo < DURATION_SPREAD_MINUTES:
        return None
    return (
        f"the same price is quoted with inconsistent durations "
        f"{sorted(durations)} (a real itinerary cannot vary {lo}-{hi} min "
        "while its price is byte-identical)"
    )


def _corroboration(
    rows: Sequence[PricePoint], route: tuple[str, str], guard: FareGuard
) -> list[str]:
    """The itinerary tells that make a far-out flat run a placeholder.

    Both tells are corroborating only (Rule 3): neither is a drop rule on its
    own, and a run that has NEITHER is a genuine far-out flat fare, which the
    guard leaves alone.
    """
    notes: list[str] = []
    impossible = _impossible_durations(rows, route, guard.min_duration_minutes)
    if impossible:
        floor = min_duration_minutes(route, rows[0].stop_count, guard.min_duration_minutes)
        notes.append(
            f"{len(impossible)} of {len(rows)} day(s) quote a duration below the "
            f"route's minimum plausible {floor} min"
        )
    disagree = _durations_disagree(rows)
    if disagree:
        notes.append(disagree)
    return notes


def _placeholder_families(
    families: dict[tuple[str, int, str], list[PricePoint]],
    route: tuple[str, str],
    guard: FareGuard,
) -> dict[tuple[str, int, str], dict]:
    """The families that carry the placeholder signature.

    A family is a placeholder when ONE of its byte-identical prices dominates
    `min_flat_run_days` or more of its far-out days AND the family carries a
    Rule 2 tell. Returns {family: {"dominant": cents, "band_hi": cents,
    "note": reason}}; families absent from the result are real and stay.
    """
    out: dict[tuple[str, int, str], dict] = {}
    for family, rows in families.items():
        days_by_price: dict[int, set[str]] = {}
        for row in rows:
            days_by_price.setdefault(row.price_cents, set()).add(row.departure_date)
        if not days_by_price:
            continue
        # The dominant price: the one quoted on the most far-out days.
        dominant = max(
            days_by_price.items(), key=lambda item: len(item[1])
        )[0]
        run_days = len(days_by_price[dominant])
        if run_days < guard.min_flat_run_days:
            continue
        # The corroborating tell must belong to the byte-identical run itself:
        # the days that quote the dominant price.
        run_rows = [r for r in rows if r.price_cents == dominant]
        notes = _corroboration(run_rows, route, guard)
        if not notes:
            # A byte-identical far-out price with consistent, plausible
            # durations is a real fare that simply held - leave it alone.
            continue
        band_hi = int(dominant * (100 + guard.max_flat_spread) / 100)
        carrier, stops, cabin = family
        first = _day(run_rows[0].departure_date)
        captured = _capture_day(run_rows[0])
        horizon = (
            (first - captured).days
            if first is not None and captured is not None
            else 0
        )
        out[family] = {
            "dominant": dominant,
            "band_hi": band_hi,
            "note": (
                f"{run_days} far-out departure day(s) at the byte-identical "
                f"{dominant / 100:.2f} {rows[0].currency} "
                f"({carrier or 'carrier?'}, {stops}-stop, {cabin}), the "
                f"earliest {horizon} days after its own capture - the flat "
                "far-future block Google prints for days it has not loaded "
                f"inventory for; {'; '.join(notes)}"
            ),
        }
    return out


def _excluded_prices_in_family(
    family: tuple[str, int, str],
    rows: Sequence[PricePoint],
    info: dict,
) -> set[int]:
    """Every price in the family up to the band ceiling joins the exclusion set.

    The dominant price is the byte-identical one (Rule 1); the prices up to
    `max_flat_spread` above it are its observed siblings (the EUR 367 day of
    the EUR 360 block). A price above the band is a genuinely different quote
    and is not excluded.
    """
    band_hi = info["band_hi"]
    return {
        row.price_cents
        for row in rows
        if row.price_cents <= band_hi
    }


# --- the public interface ---------------------------------------------------


def screen(
    points: Iterable[PricePoint],
    route: tuple[str, str],
    guard: FareGuard | None = None,
    today: _dt.date | None = None,
) -> Verdict:
    """Apply the fare guard to one poll's candidate fares.

    Rule 1 flags a far-out family whose byte-identical price runs on
    `min_flat_run_days`+ days; Rule 2 requires a corroborating tell before
    anything is refused; the sibling band closes off the 367-style sibling.
    Everything else is accepted - in particular a cheap fare with a long
    connection (Rule 3) and a far-out flat price whose durations are
    consistent and plausible (the EUR 1369 United block). `today` is accepted
    for caller symmetry and tests; the horizon is anchored per row on each
    row's own capture date.
    """
    guard = (guard or FareGuard()).resolved()
    candidates = list(points)
    families = _far_out_families(candidates, guard.far_future_days)
    flagged = _placeholder_families(families, route, guard)
    if not flagged:
        ordered = sorted(
            candidates,
            key=lambda p: (p.departure_date, p.stop_count, p.cabin, p.price_cents),
        )
        return Verdict(accepted=tuple(ordered), rejected=())

    rejected: list[Rejection] = []
    refused: set[int] = set()
    for family, info in sorted(flagged.items()):
        carrier, stops, cabin = family
        rows = families[family]
        excluded = _excluded_prices_in_family(family, rows, info)
        for point in candidates:
            if _family_key(point) != family or point.price_cents not in excluded:
                continue
            if not _is_far_future(point, guard.far_future_days):
                continue
            if id(point) in refused:
                continue
            refused.add(id(point))
            rejected.append(
                Rejection(
                    departure_date=point.departure_date,
                    stop_count=point.stop_count,
                    cabin=point.cabin,
                    price_cents=point.price_cents,
                    currency=point.currency,
                    rule="flat_price_run",
                    detail=info["note"],
                    carrier=point.carrier or "",
                )
            )

    kept = [p for p in candidates if id(p) not in refused]
    ordered = sorted(
        kept, key=lambda p: (p.departure_date, p.stop_count, p.cabin, p.price_cents)
    )
    return Verdict(accepted=tuple(ordered), rejected=tuple(rejected))


def implausible_prices(
    points: Iterable[PricePoint],
    route: tuple[str, str],
    guard: FareGuard | None = None,
) -> dict[int, str]:
    """Prices whose pattern is the placeholder signature, with reasons.

    The forward guard (`screen`) runs on live candidates at the fetch/store
    boundary; this re-applies the same Rules 1+2 (+ the sibling band) to rows
    already stored - including rows captured before the guard existed - so
    every read that quotes a "low" can drop the placeholder prices first.
    Returns {price_cents: reason}; a price absent from the result is plausible.
    """
    guard = (guard or FareGuard()).resolved()
    families = _far_out_families(list(points), guard.far_future_days)
    flagged = _placeholder_families(families, route, guard)
    out: dict[int, str] = {}
    for family, info in sorted(flagged.items()):
        rows = families[family]
        for price in sorted(_excluded_prices_in_family(family, rows, info)):
            out[price] = info["note"]
    return out


def quarantine_line(verdict: Verdict) -> str:
    """One human-readable line describing a poll's rejections, for the log."""
    if not verdict.rejected:
        return ""
    days = len({r.departure_date for r in verdict.rejected})
    rules = sorted({r.rule for r in verdict.rejected})
    prices = sorted({r.price_cents for r in verdict.rejected})
    return (
        f"fare guard: rejected {len(verdict.rejected)} fare(s) over "
        f"{days} departure day(s) as placeholder (rules: {', '.join(rules)}; "
        f"prices: {', '.join(f'{p / 100:.2f}' for p in prices)}); "
        "they are NOT stored, so they cannot become an all-time low"
    )
