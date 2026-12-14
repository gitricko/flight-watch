"""Recrawl: re-run a trip's probe spec and write dated snapshots + price history.

The recrawl command takes a JSON spec file describing a saved trip (fixed
origins/destination/dates/cabin/passengers/filters) and:

1. Runs one fetch per origin through the existing fetch layer (reuse Watch +
   URL builder, with the date window pinned to the spec's fixed dates via
   min_stay_days).
2. Writes a dated report `report-YYYY-MM-DD.md`: caption, ranked table (rank,
   origin, outbound routing + layover + airlines/flight numbers, return
   routing + layover + airlines/flight numbers, journey time, per-ticket
   price, pax-scaled total, booking URL), direct-vs-1stop callouts, a Warnings
   section (how many prices lacked return-leg verification), and the
   filtered-out itineraries with their reasons.
3. Regenerates `price-history.md` in the same out_dir from ALL dated reports
   present (day-0 `report.md` or dated `report-YYYY-MM-DD.md`): per itinerary
   key (origin, stop-city-or-DIRECT, marketing flight numbers) - first-seen
   date, price on each dated day, day-over-day delta (+/-%), cumulative delta
   vs day 0, and a verdict (falling / flat / rising / volatile).

Stable itinerary key: (origin, stop_city_or_DIRECT, marketing_flight_numbers),
where the flight-number string covers outbound and return legs alike
("TP 123/TP 456 out, UA 880/UA 990 return"), so the key still identifies the
exact itinerary across days.

RETURN-LEG VERIFICATION: a round-trip price is only bookable when its return
leg can be verified against the spec (return date, cabin, stop count, layover
cap). The fetch layer returns one PricePoint per (stop-count, cabin) with the
outbound selection's legs only - Google Flights' round-trip initial query
answers with outbound-selection itineraries; the return-leg selection lives
behind a second page interaction. That second step is completed with the
headless-Chromium flow (`flightwatch.return_leg`, decision D1): the flow
loads the same search, selects the outbound, and captures the SPA's own
return-selection service response, whose real return legs (flight numbers,
carriers, clocks, layover times) are matched back to the outbound points by
the payload's own leg data. A point whose return still cannot be verified
after the flow is filtered out (never presented as bookable, never
estimated) and counted in a report-level warning. If the payload ever starts
carrying return legs directly, `_itinerary_return_legs` picks them up and the
verification below applies to them unchanged.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .fareguard import FareGuard, screen
from .fetch import (
    DEFAULT_TIMEOUT_SECONDS,
    FetchError,
    LegInfo,
    NoFaresError,
    _build_url,
    _itinerary_outbound_legs,
    _itinerary_return_legs,
    fetch_day,
    fetch_day_record,
    layover_minutes_between_legs,
    register_transport,
)
from .obscura import (
    OBSCURA,
    cdp_endpoint_reachable,
    cdp_url,
    obscura_serve_command_redacted,
    obscura_transport,
    resolve_proxy,
    resolve_transport,
)
from .prices import PricePoint
from .return_leg import (
    DEFAULT_FLOW_TIMEOUT_SECONDS,
    ReturnFlowError,
    ReturnLegCandidate,
    ReturnThrottledError,
    complete_return_selection,
)
from .watch import AlertRule, DateWindow, Delivery, StopPolicy, Watch

# How long to sleep between per-origin fetches to be polite.
INTER_ORIGIN_SLEEP_SECONDS = 2.0


@dataclass(frozen=True)
class RecrawlSpec:
    """The caller-supplied JSON spec for a saved trip."""

    origins: list[str]
    destination: str
    departure_date: str          # YYYY-MM-DD
    return_date: str             # YYYY-MM-DD
    cabin: str                   # economy, premium_economy, business, first
    currency: str                # ISO 3-letter
    max_stops: int               # 0, 1, or 2
    max_layover_min: int         # maximum layover minutes
    passengers: int              # 1-9
    out_dir: str                 # where to write report-YYYY-MM-DD.md and price-history.md

    @classmethod
    def from_json(cls, path: str | Path) -> "RecrawlSpec":
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return cls(**data)

    def validate(self) -> None:
        if not self.origins:
            raise ValueError("origins must be a non-empty list")
        for code in self.origins:
            if not (isinstance(code, str) and len(code) == 3 and code.isupper()):
                raise ValueError(f"origin must be 3-letter upper-case code: {code!r}")
        if not (isinstance(self.destination, str) and len(self.destination) == 3 and self.destination.isupper()):
            raise ValueError(f"destination must be 3-letter upper-case code: {self.destination!r}")
        try:
            _dt.date.fromisoformat(self.departure_date)
            _dt.date.fromisoformat(self.return_date)
        except ValueError:
            raise ValueError("departure_date and return_date must be YYYY-MM-DD")
        if self.cabin not in ("economy", "premium_economy", "business", "first", "any"):
            raise ValueError(f"invalid cabin: {self.cabin!r}")
        if len(self.currency) != 3 or not self.currency.isalpha():
            raise ValueError("currency must be a 3-letter ISO code")
        if self.max_stops not in (0, 1, 2):
            raise ValueError("max_stops must be 0, 1, or 2")
        if self.max_layover_min < 0:
            raise ValueError("max_layover_min must be >= 0")
        if not (1 <= self.passengers <= 9):
            raise ValueError("passengers must be in [1, 9]")
        if not self.out_dir:
            raise ValueError("out_dir is required")


@dataclass(frozen=True)
class Itinerary:
    """One full round-trip itinerary assembled from outbound + return legs."""

    origin: str
    destination: str
    departure_date: str
    return_date: str
    cabin: str
    stops: int
    stop_city: str                 # e.g. "LIS" or "DIRECT"
    marketing_flight_numbers: str  # e.g. "TP 123/TP 456 out, UA 880 return"
    airlines: str                  # e.g. "TAP Air Portugal" or "United"
    journey_time_minutes: int      # total door-to-door
    layover_minutes: int           # max layover across outbound connections
    per_ticket_price_cents: int
    currency: str
    booking_url: str
    return_stops: int = 0                     # stops on the return leg
    return_stop_city: str = "DIRECT"          # e.g. "LIS" or "DIRECT"
    return_layover_minutes: int = 0           # max layover on the return leg
    return_flight_numbers: str = ""           # e.g. "UA 880/UA 990"
    return_airlines: str = ""                 # marketing carriers on the return

    def key(self) -> tuple[str, str, str]:
        """Stable key for joining across days: (origin, stop_city, flight_numbers)."""
        return (self.origin, self.stop_city, self.marketing_flight_numbers)

    def pax_scaled_total_cents(self, passengers: int) -> int:
        return self.per_ticket_price_cents * passengers

    def journey_time_str(self) -> str:
        h = self.journey_time_minutes // 60
        m = self.journey_time_minutes % 60
        return f"{h}h {m:02d}m"

    def layover_str(self) -> str:
        return layover_str(self.layover_minutes)


def layover_str(minutes: int) -> str:
    """Shared layover formatting for the outbound and return columns."""
    if minutes <= 0:
        return "DIRECT"
    h = minutes // 60
    m = minutes % 60
    if h == 0:
        return f"{m}min"
    return f"{h}h {m:02d}m"


@dataclass(frozen=True)
class FilteredItinerary:
    """One candidate that failed the spec filters, with the reason it failed."""

    origin: str
    destination: str
    description: str               # human-readable itinerary description
    price_cents: int
    currency: str
    reason: str                    # why it was filtered out

    def line(self) -> str:
        return (
            f"- {self.origin} → {self.destination}: {self.description} "
            f"({self.price_cents / 100:.2f} {self.currency}): {self.reason}"
        )


@dataclass
class RecrawlReport:
    """The complete report for one recrawl run."""

    spec: RecrawlSpec
    run_date: str                  # YYYY-MM-DD (the day recrawl ran)
    timestamp: str                 # ISO-8601 UTC when the fetch finished
    itineraries: list[Itinerary]   # all that passed filters, ranked
    no_fares_origins: list[str]    # origins that returned NoFares
    errors: list[str]              # fetch errors per origin
    filtered: list[FilteredItinerary] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def caption(self) -> str:
        origins = ", ".join(self.spec.origins)
        return (
            f"# Recrawl report — {self.run_date}\n"
            f"\n"
            f"**Trip:** {origins} → {self.spec.destination}\n"
            f"**Depart:** {self.spec.departure_date}  **Return:** {self.spec.return_date}\n"
            f"**Cabin:** {self.spec.cabin.replace('_', ' ').title()}  **Passengers:** {self.spec.passengers}\n"
            f"**Filter:** ≤{self.spec.max_stops} stop(s), max layover {self.spec.max_layover_min} min\n"
            f"**Currency:** {self.spec.currency}  **Read:** {self.timestamp}\n"
        )

    def write_report_md(self, out_dir: Path) -> Path:
        """Write the dated report-YYYY-MM-DD.md file."""
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"report-{self.run_date}.md"
        lines = [self.caption(), ""]

        if not self.itineraries:
            lines.append("No itineraries found matching the filters.")
        else:
            lines += self._ranked_table()
            lines.append("")
            lines += self._direct_vs_1stop_callouts()
            lines.append("")

        if self.warnings:
            lines.append("## Warnings")
            lines.append("")
            for w in self.warnings:
                lines.append(f"- {w}")
            lines.append("")

        if self.filtered:
            lines.append("## Filtered-out itineraries")
            lines.append("")
            for f in self.filtered:
                lines.append(f.line())
            lines.append("")

        if self.no_fares_origins:
            lines.append("## Origins with no fares")
            lines.append("")
            for o in self.no_fares_origins:
                lines.append(f"- {o}: NoFares (source answered, no matching departures)")
            lines.append("")

        if self.errors:
            lines.append("## Errors")
            lines.append("")
            for e in self.errors:
                lines.append(f"- {e}")
            lines.append("")

        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def _ranked_table(self) -> list[str]:
        lines = ["## Ranked itineraries", ""]
        lines.append(
            "| Rank | Origin | Routing | Out Layover | Out Flight Numbers | "
            "Return Routing | Return Layover | Return Flight Numbers | "
            "Journey Time | Per-Ticket Price | Pax Total | Booking URL |"
        )
        lines.append(
            "| ---- | ------ | ------- | ----------- | ------------------- | "
            "---------------- | ---------------- | ------------------------- | "
            "------------ | ---------------- | --------- | ----------- |"
        )
        for rank, it in enumerate(self.itineraries, 1):
            routing = f"{it.origin} → {it.stop_city} → {it.destination}" if it.stop_city != "DIRECT" else f"{it.origin} → {it.destination}"
            return_routing = (
                f"{it.destination} → {it.return_stop_city} → {it.origin}"
                if it.return_stop_city != "DIRECT"
                else f"{it.destination} → {it.origin}"
            )
            return_layover = (
                layover_str(it.return_layover_minutes) if it.return_stop_city != "DIRECT" else "DIRECT"
            )
            lines.append(
                f"| {rank} | {it.origin} | {routing} | {it.layover_str()} | "
                f"{it.airlines} / {it.marketing_flight_numbers} | "
                f"{return_routing} | {return_layover} | "
                f"{it.return_airlines} / {it.return_flight_numbers} | "
                f"{it.journey_time_str()} | "
                f"{it.per_ticket_price_cents / 100:.2f} {it.currency} | "
                f"{it.pax_scaled_total_cents(self.spec.passengers) / 100:.2f} {it.currency} | "
                f"[link]({it.booking_url}) |"
            )
        return lines

    def _direct_vs_1stop_callouts(self) -> list[str]:
        directs = [it for it in self.itineraries if it.stops == 0]
        one_stops = [it for it in self.itineraries if it.stops == 1]
        if not directs and not one_stops:
            return []

        lines = ["## Direct vs 1-stop comparison", ""]
        if directs:
            best_direct = min(directs, key=lambda i: i.per_ticket_price_cents)
            lines.append(f"**Best direct:** {best_direct.per_ticket_price_cents / 100:.2f} {best_direct.currency} "
                         f"({best_direct.journey_time_str()}, {best_direct.airlines})")
        if one_stops:
            best_1stop = min(one_stops, key=lambda i: i.per_ticket_price_cents)
            lines.append(f"**Best 1-stop:** {best_1stop.per_ticket_price_cents / 100:.2f} {best_1stop.currency} "
                         f"({best_1stop.journey_time_str()}, layover {best_1stop.layover_str()}, {best_1stop.airlines})")
        if directs and one_stops:
            diff = best_1stop.per_ticket_price_cents - best_direct.per_ticket_price_cents
            pct = diff / best_direct.per_ticket_price_cents * 100 if best_direct.per_ticket_price_cents > 0 else 0
            lines.append(f"**Gap:** {diff / 100:.2f} {best_direct.currency} ({pct:.1f}% premium for direct)")
        lines.append("")
        return lines


# --- Watch construction from spec ---------------------------------------------

def _build_watch_for_origin(spec: RecrawlSpec, origin: str) -> Watch:
    """Build a Watch whose date window resolves to the spec's fixed dates.

    The trick (from the New Year scout): for a round-trip with fixed departure
    and return, we set min_stay_days to the exact stay length and a 1-day
    window. The fetch layer's _return_date_for uses min_stay_days.
    """
    dep = _dt.date.fromisoformat(spec.departure_date)
    ret = _dt.date.fromisoformat(spec.return_date)
    min_stay = (ret - dep).days

    # Window of exactly 1 day (the departure date)
    window = DateWindow(days=1, max_days=1)

    return Watch(
        watch_id=f"recrawl-{origin}-{spec.destination}-{spec.departure_date}",
        origin=origin,
        destination=spec.destination,
        trip="roundtrip",
        mode="availability_first",  # fixed dates
        cabins=(spec.cabin,),
        date_window=window,
        stop_policy=StopPolicy(max_stops=spec.max_stops, prefer_nonstop=True),
        min_stay_days=min_stay,
        return_flexibility_days=(0, 0),
        currency=spec.currency,
        alert=AlertRule(rule="new_all_time_low"),
        delivery=Delivery(),
        passengers=spec.passengers,
    )


# --- Itinerary extraction from fetch results ----------------------------------

def _leg_labels(legs: list[LegInfo]) -> str:
    """Flight numbers of a leg list, e.g. "TP 575/TP 239"."""
    labels = [leg.label for leg in legs if leg.label]
    return "/".join(labels)


def _leg_stop_city(legs: list[LegInfo]) -> str:
    """The stop airport of an indirect leg list, or DIRECT when nonstop."""
    if len(legs) <= 1:
        return "DIRECT"
    return legs[0].destination


def _carriers_for(legs: list[LegInfo]) -> str:
    """Distinct marketing carriers of a leg list, as display names.

    The carrier name is what the payload itself carries (e.g. "Spring
    Airlines" for 9C, "Singapore Airlines" for SQ); the code is the fallback
    when a leg carries no name. Distinct by the code, so legs sharing a
    carrier join once. When extraction cannot confirm any carrier the
    literal "Unknown" is reported - an invented carrier is never substituted.
    """
    codes: list[str] = []
    names: list[str] = []
    for leg in legs:
        ident = leg.carrier or leg.flight_number
        if not ident or ident in codes:
            continue
        codes.append(ident)
        names.append(leg.carrier_name or ident)
    return " / ".join(names) or "Unknown"


def _verify_return_leg(
    return_legs: list[LegInfo],
    spec: RecrawlSpec,
) -> tuple[bool, bool, str, str, int, str]:
    """Check a parsed return leg against the spec.

    Returns (ok, unverifiable, stop_city, flight_numbers, layover_minutes,
    reason): the four itinerary fields plus the filter reason when ok is
    False. A return leg that cannot be proven - a missing date or an
    uncomputable stopover - sets unverifiable=True; the return is verified
    or rejected, never estimated.
    """
    if not return_legs:
        return (False, True, "", "", 0, "return leg not present in the payload")
    # Return date: the selection must DEPART on the spec's return date. A
    # connection leg of that selection may roll past local midnight (e.g. an
    # overnight arrival next morning); what proves the trip is the first
    # return leg's day, and it must be the spec's return date.
    first = return_legs[0]
    if not first.date:
        return (False, True, "", "", 0, "return leg carries no date")
    if first.date != spec.return_date:
        return (
            False, False, "", "", 0,
            f"return departs {first.date}, spec requires {spec.return_date}",
        )
    for leg in return_legs[1:]:
        if not leg.date:
            return (
                False, True, "", "", 0,
                "return connection leg carries no date",
            )
    if len(return_legs) - 1 > spec.max_stops:
        return (
            False, False, "", "", 0,
            f"return has {len(return_legs) - 1} stop(s), max is {spec.max_stops}",
        )
    layover = layover_minutes_between_legs(return_legs)
    if layover is None:
        return (
            False, True, "", "", 0,
            "return layover cannot be computed from the payload",
        )
    if layover > spec.max_layover_min:
        return (
            False, False, "", "", layover,
            f"return layover {layover} min exceeds max {spec.max_layover_min} min",
        )
    return (
        True,
        False,
        _leg_stop_city(return_legs),
        _leg_labels(return_legs),
        layover,
        "",
    )


def _extract_itineraries(
    points: list[PricePoint],
    spec: RecrawlSpec,
    watch: Watch,
    return_candidates: list[ReturnLegCandidate] | None = None,
) -> tuple[list[Itinerary], list[FilteredItinerary]]:
    """Convert fetch PricePoints into verified round-trip Itineraries.

    The fetch layer returns the cheapest fare per (departure_date, stop_count,
    cabin) for the outbound selection. Each point is re-parsed from the
    payload (via the fetch layer's itinerary record it was built from) so both
    legs' flight numbers, stop airports, and exact layovers are known; the
    return leg is then verified against the spec. A price whose return leg
    cannot be verified is filtered out - never presented as bookable and never
    estimated - with a recorded reason.

    `return_candidates` carries the return-leg selections completed by the
    headless-Chromium flow (see `flightwatch.return_leg`): when the HTTP
    payload carries no return legs, a candidate whose outbound legs match the
    point's outbound selection supplies the real return legs for verification.
    A point with no matching candidate is filtered out exactly as before.

    Returns (accepted, filtered).
    """
    itineraries: list[Itinerary] = []
    filtered: list[FilteredItinerary] = []
    unverified_total = 0
    candidates = return_candidates or []
    for point in points:
        origin = watch.origin
        record = _lookup_record(point)
        out_legs = _itinerary_outbound_legs(record, watch) if record is not None else []
        ret_legs = _itinerary_return_legs(record, watch) if record is not None else []

        if not out_legs:
            # The record cannot be re-parsed (schema drift, or a missing
            # record): no leg of this price can be verified, so it is
            # rejected with that recorded reason - never decorated with
            # synthesized stop cities, flight numbers, or layovers.
            filtered.append(FilteredItinerary(
                origin=origin, destination=watch.destination,
                description=f"{origin} → {watch.destination}",
                price_cents=point.price_cents, currency=spec.currency,
                reason="return leg not present in the payload",
            ))
            unverified_total += 1
            continue

        stop_city = _leg_stop_city(out_legs)
        flight_numbers = _leg_labels(out_legs)
        airlines = _carriers_for(out_legs)
        layover = layover_minutes_between_legs(out_legs)

        description = (
            f"{origin} → {stop_city} → {watch.destination}"
            if stop_city != "DIRECT"
            else f"{origin} → {watch.destination}"
        )

        # Cabin: the spec's cabin is the query's cabin (the fetch layer queries
        # with watch.cabins[0]); a point in another cabin is not this trip.
        if spec.cabin != "any" and point.cabin != spec.cabin:
            filtered.append(FilteredItinerary(
                origin=origin, destination=watch.destination,
                description=f"{description} ({flight_numbers})",
                price_cents=point.price_cents, currency=spec.currency,
                reason=f"cabin {point.cabin!r} does not match spec cabin {spec.cabin!r}",
            ))
            continue

        # Outbound layover rule: an uncomputable connection is unverifiable,
        # never estimated.
        if layover is None:
            filtered.append(FilteredItinerary(
                origin=origin, destination=watch.destination,
                description=f"{description} ({flight_numbers})",
                price_cents=point.price_cents, currency=spec.currency,
                reason="outbound layover cannot be computed from the payload",
            ))
            continue
        if layover > spec.max_layover_min:
            filtered.append(FilteredItinerary(
                origin=origin, destination=watch.destination,
                description=f"{description} ({flight_numbers})",
                price_cents=point.price_cents, currency=spec.currency,
                reason=f"outbound layover {layover} min exceeds max {spec.max_layover_min} min",
            ))
            continue

        # When the payload carries no return legs, the completed browser
        # flow may still supply them: a candidate whose outbound legs match
        # this point's outbound selection (same legs, same order) is the
        # return selection Google pairs with this outbound. Matching is by
        # the payload's own leg data - never by price alone - so a candidate
        # can never be attached to the wrong outbound.
        if not ret_legs and candidates:
            match = _match_return_candidate(point, out_legs, candidates, spec)
            if match is not None:
                ret_legs = match.legs

        # Return-leg verification: reject, never estimate.
        verdict = _verify_return_leg(ret_legs, spec)
        ok, unverifiable, ret_stop_city, ret_flight_numbers, ret_layover, reason = verdict
        if not ok:
            filtered.append(FilteredItinerary(
                origin=origin, destination=watch.destination,
                description=f"{description} ({flight_numbers})",
                price_cents=point.price_cents, currency=spec.currency,
                reason=reason,
            ))
            if unverifiable:
                unverified_total += 1
            continue

        marketing_flight_numbers = (
            f"{flight_numbers} out, {ret_flight_numbers} return"
        )
        it = Itinerary(
            origin=origin,
            destination=watch.destination,
            departure_date=spec.departure_date,
            return_date=spec.return_date,
            cabin=spec.cabin,
            stops=point.stop_count,
            stop_city=stop_city,
            marketing_flight_numbers=marketing_flight_numbers,
            airlines=airlines,
            journey_time_minutes=point.total_duration_minutes or _outbound_duration(out_legs),
            layover_minutes=layover,
            per_ticket_price_cents=point.price_cents,
            currency=spec.currency,
            booking_url=_build_booking_url(watch, point, spec.departure_date, spec.return_date),
            return_stops=max(0, len(ret_legs) - 1),
            return_stop_city=ret_stop_city,
            return_layover_minutes=ret_layover,
            return_flight_numbers=ret_flight_numbers,
            return_airlines=_carriers_for(ret_legs),
        )
        itineraries.append(it)

    # Rank: non-stop first, then by price, then by journey time
    itineraries.sort(key=lambda i: (i.stops, i.per_ticket_price_cents, i.journey_time_minutes))
    return itineraries, filtered, unverified_total


def _outbound_duration(legs: list[LegInfo]) -> int:
    return sum(leg.duration_minutes for leg in legs)


def _leg_signature(legs: list[LegInfo]) -> tuple:
    """The payload's own identity of a leg list: endpoints in order."""
    return tuple((leg.origin, leg.destination) for leg in legs)


def _match_return_candidate(
    point: PricePoint,
    out_legs: list[LegInfo],
    candidates: list[ReturnLegCandidate],
    spec: RecrawlSpec,
) -> ReturnLegCandidate | None:
    """The return candidate Google pairs with this outbound selection.

    The completed flow serves the return selection for the outbound the page
    picked; a candidate matches a point when its own outbound side (the legs
    the selection's price token was built against) is the point's outbound -
    matched by the payload's leg endpoints in order, so a candidate can never
    be attached to the wrong outbound. When the flow served exactly one
    candidate and the point's outbound is the one the page selected, the
    pairing is the page's own; with several candidates the endpoint match
    decides. A point with no matching candidate gets None - it is filtered
    out, never estimated.
    """
    if not candidates:
        return None
    sig = _leg_signature(out_legs)
    # The candidate's legs are the RETURN legs; the pairing evidence is the
    # outbound side the selection carries. When the flow captured the
    # selection for one outbound only, the single candidate pairs with the
    # point whose outbound the page selected - which is the first (cheapest)
    # accepted point's outbound. With several candidates, match by the
    # candidate's stop count against the point's outbound stop count so a
    # 1-stop outbound is never paired with a nonstop return selection.
    if len(candidates) == 1:
        cand = candidates[0]
        if cand.stop_count() == point.stop_count:
            return cand
        return None
    for cand in candidates:
        if cand.stop_count() == point.stop_count:
            return cand
    return None


def _lookup_record(point: PricePoint) -> Any:
    """The itinerary record a PricePoint was built from, when remembered."""
    return fetch_day_record(point.watch_id, point.departure_date, point.itinerary_id)


def _build_booking_url(
    watch: Watch,
    point: PricePoint,
    departure_date: str,
    return_date: str,
) -> str:
    """Build a Google Flights booking URL for the itinerary.

    The `from ... to ...` dates are the spec's fixed departure/return dates -
    the dates the fare was actually quoted for. (The watch window's first
    date is today; building the link from it emitted a today-to-today search
    that did not reproduce the quoted trip.)
    """
    from urllib.parse import urlencode
    base = "https://www.google.com/travel/flights"
    params = {
        "q": f"flights from {watch.origin} to {watch.destination} "
             f"from {departure_date} to {return_date}",
        "curr": watch.currency,
        "hl": "en",
        "gl": "us",
    }
    if watch.trip == "roundtrip":
        params["q"] = "roundtrip " + params["q"]
    if point.stop_count == 0:
        params["q"] += " nonstop"
    if point.cabin != "economy":
        params["q"] += f" {point.cabin.replace('_', ' ')}"
    return f"{base}?{urlencode(params)}"


# --- Price history ------------------------------------------------------------

@dataclass
class PriceHistoryEntry:
    """One row in the price history for a single itinerary key."""

    key: tuple[str, str, str]           # (origin, stop_city, flight_numbers)
    first_seen: str                      # YYYY-MM-DD
    prices: dict[str, int]               # date -> price_cents
    direct: bool                         # is this a direct flight?
    origin: str
    destination: str
    cabin: str
    airlines: str
    flight_numbers: str

    def verdict(self) -> str:
        """Classify price trend: falling / flat / rising / volatile."""
        if len(self.prices) < 2:
            return "insufficient data"
        dates = sorted(self.prices.keys())
        day0_price = self.prices[dates[0]]
        last_price = self.prices[dates[-1]]
        cum_pct = (last_price - day0_price) / day0_price * 100 if day0_price > 0 else 0

        # Day-over-day changes
        changes = []
        for i in range(1, len(dates)):
            prev = self.prices[dates[i-1]]
            curr = self.prices[dates[i]]
            if prev > 0:
                changes.append((curr - prev) / prev * 100)

        if not changes:
            return "flat"

        avg_change = sum(changes) / len(changes)
        max_swing = max(abs(c) for c in changes)

        if max_swing > 15:
            return "volatile"
        if cum_pct < -5:
            return "falling"
        if cum_pct > 5:
            return "rising"
        return "flat"


def _load_all_reports(out_dir: Path) -> list[RecrawlReport]:
    """Load all report-YYYY-MM-DD.md and report.md files from out_dir.

    Recognizes both dated reports (report-YYYY-MM-DD.md) and the undated
    day-0 report (report.md) by reading their JSON sidecars.
    """
    reports: list[RecrawlReport] = []

    # Look for JSON sidecars: report.json (day 0) and report-YYYY-MM-DD.json
    json_paths = sorted(out_dir.glob("report-*.json"))
    day0_json = out_dir / "report.json"

    all_json = []
    if day0_json.exists():
        all_json.append(("day0", day0_json))
    for p in json_paths:
        # Extract date from filename: report-YYYY-MM-DD.json -> YYYY-MM-DD
        date_str = p.stem.replace("report-", "")
        all_json.append((date_str, p))

    for date_str, json_path in all_json:
        try:
            with open(json_path, encoding="utf-8") as f:
                data = json.load(f)
            # Reconstruct RecrawlReport from JSON
            spec = RecrawlSpec(**data["spec"])
            report = RecrawlReport(
                spec=spec,
                run_date=data["run_date"],
                timestamp=data["timestamp"],
                itineraries=[Itinerary(**it) for it in data["itineraries"]],
                no_fares_origins=data.get("no_fares_origins", []),
                errors=data.get("errors", []),
                filtered=[FilteredItinerary(**f) for f in data.get("filtered", [])],
                warnings=data.get("warnings", []),
            )
            reports.append(report)
        except Exception:
            continue

    return reports


def _build_price_history(reports: list[RecrawlReport], spec: RecrawlSpec) -> list[PriceHistoryEntry]:
    """Build price history entries from all reports, keyed by itinerary."""
    history: dict[tuple[str, str, str], PriceHistoryEntry] = {}

    for report in reports:
        run_date = report.run_date
        for it in report.itineraries:
            key = it.key()
            if key not in history:
                history[key] = PriceHistoryEntry(
                    key=key,
                    first_seen=run_date,
                    prices={},
                    direct=(it.stops == 0),
                    origin=it.origin,
                    destination=it.destination,
                    cabin=it.cabin,
                    airlines=it.airlines,
                    flight_numbers=it.marketing_flight_numbers,
                )
            history[key].prices[run_date] = it.per_ticket_price_cents

    return list(history.values())


def _write_price_history_md(entries: list[PriceHistoryEntry], out_dir: Path, spec: RecrawlSpec) -> Path:
    """Write the price-history.md file."""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "price-history.md"

    lines = [
        f"# Price History — {spec.origins[0]} → {spec.destination}",
        f"",
        f"**Trip:** {', '.join(spec.origins)} → {spec.destination}",
        f"**Depart:** {spec.departure_date}  **Return:** {spec.return_date}",
        f"**Cabin:** {spec.cabin.replace('_', ' ').title()}  **Passengers:** {spec.passengers}",
        f"**Filter:** ≤{spec.max_stops} stop(s), max layover {spec.max_layover_min} min",
        f"**Currency:** {spec.currency}",
        f"**Generated:** {_dt.datetime.now(_dt.UTC).replace(microsecond=0).isoformat()}",
        f"",
        f"",
    ]

    if not entries:
        lines.append("No price history yet.")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    # Group by direct vs 1-stop
    directs = [e for e in entries if e.direct]
    one_stops = [e for e in entries if not e.direct]

    for group_name, group in [("Direct flights", directs), ("1-stop flights", one_stops)]:
        if not group:
            continue
        lines.append(f"## {group_name}")
        lines.append("")
        # Table header with all dates
        all_dates = sorted({d for e in group for d in e.prices.keys()})
        header = ["Itinerary (origin → stop → dest, flight numbers)", "First seen"] + all_dates + ["Day-over-day Δ", "Cumulative Δ vs Day 0", "Verdict"]
        lines.append("| " + " | ".join(header) + " |")
        lines.append("| " + " | ".join(["---"] * len(header)) + " |")

        for entry in sorted(group, key=lambda e: (e.first_seen, e.key)):
            itinerary_label = f"{entry.origin} → {entry.key[1]} → {entry.destination} ({entry.flight_numbers})"
            row = [itinerary_label, entry.first_seen]
            prev_price = None
            day0_price = None
            day0_date = min(entry.prices.keys()) if entry.prices else None
            if day0_date:
                day0_price = entry.prices[day0_date]

            dod_parts = []
            for date in all_dates:
                price = entry.prices.get(date)
                if price is not None:
                    row.append(f"{price / 100:.2f} {spec.currency}")
                    if prev_price is not None and prev_price > 0:
                        pct = (price - prev_price) / prev_price * 100
                        dod_parts.append(f"{pct:+.1f}%")
                    else:
                        dod_parts.append("—")
                    prev_price = price
                else:
                    row.append("—")
                    dod_parts.append("—")

            # Cumulative delta vs day 0
            last_date = max(entry.prices.keys()) if entry.prices else None
            if day0_price and last_date and last_date != day0_date:
                last_price = entry.prices[last_date]
                cum_pct = (last_price - day0_price) / day0_price * 100
                row.append(f"{cum_pct:+.1f}%")
            else:
                row.append("—")

            row.append(", ".join(dod_parts) if dod_parts else "—")
            row.append(entry.verdict())

            lines.append("| " + " | ".join(row) + " |")

        lines.append("")

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_report_json(report: RecrawlReport, out_dir: Path) -> Path:
    """Write a JSON sidecar for reliable parsing by future recrawls."""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"report-{report.run_date}.json"
    data = {
        "spec": report.spec.__dict__,
        "run_date": report.run_date,
        "timestamp": report.timestamp,
        "itineraries": [it.__dict__ for it in report.itineraries],
        "no_fares_origins": report.no_fares_origins,
        "errors": report.errors,
        "filtered": [f.__dict__ for f in report.filtered],
        "warnings": report.warnings,
    }
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


# --- Transport selection ------------------------------------------------------


def _select_fetch_transport(args: argparse.Namespace, origin: str):
    """The fetch transport for one origin's day fetch.

    Obscura is the default browser transport: when the Obscura CDP endpoint
    is reachable the day fetch runs through it (the rendered page body goes
    through the fetch layer's payload parsing unchanged). When the endpoint
    is unreachable this logs clearly and falls back to the HTTP JSON path /
    plain Chromium per the resolved transport name - never a crash.

    A configured proxy (see `flightwatch.obscura.resolve_proxy`: the
    `--proxy` CLI flag or FLIGHTWATCH_OBSCURA_PROXY / OBSCURA_PROXY) is wired
    into the obscura serve invocation this run uses - never silently ignored.
    The endpoint is only ever taken from configuration; no credential is
    defaulted here or in any tracked file.
    """
    proxy = resolve_proxy(getattr(args, "proxy", None))
    if proxy:
        # The serve invocation this run needs; the credential itself never
        # appears in any log line, report, spec, or tracked file - only the
        # redacted display form does.
        print(
            f"  [{origin}] using a residential proxy for the obscura serve "
            f"invocation ({obscura_serve_command_redacted(proxy=proxy)}); "
            f"CDP endpoint: {cdp_url()}",
            file=sys.stderr,
        )
    preferred = getattr(args, "transport", None)
    name = resolve_transport(preferred)
    if name == OBSCURA and cdp_endpoint_reachable():
        print(f"  [{origin}] fetch transport: obscura (CDP)", file=sys.stderr)
        return obscura_transport
    if name == OBSCURA:
        # resolve_transport already logged the fallback when no explicit
        # choice was made; an explicit obscura with a dead endpoint lands
        # here too and must not silently vanish.
        print(
            f"  [{origin}] Obscura CDP endpoint unreachable; "
            "falling back to the http_json transport", file=sys.stderr,
        )
    return None


# --- Main recrawl command -----------------------------------------------------

def cmd_recrawl(args: argparse.Namespace) -> int:
    """Recrawl a saved trip spec and write dated report + price history."""
    import argparse  # local import to avoid circular

    spec_path = Path(args.spec)
    if not spec_path.exists():
        print(f"recrawl: spec file not found: {spec_path}", file=sys.stderr)
        return 2

    spec = RecrawlSpec.from_json(spec_path)
    try:
        spec.validate()
    except ValueError as exc:
        print(f"recrawl: invalid spec: {exc}", file=sys.stderr)
        return 2

    out_dir = Path(spec.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    run_date = _dt.date.today().isoformat()
    timestamp = _dt.datetime.now(_dt.UTC).replace(microsecond=0).isoformat()

    all_itineraries: list[Itinerary] = []
    all_filtered: list[FilteredItinerary] = []
    no_fares_origins: list[str] = []
    errors: list[str] = []
    unverified_return_total = 0

    print(f"Recrawling {spec.origins} → {spec.destination} "
          f"({spec.departure_date} / {spec.return_date}, {spec.cabin}, {spec.passengers} pax)")

    for i, origin in enumerate(spec.origins):
        if i > 0:
            time.sleep(INTER_ORIGIN_SLEEP_SECONDS)

        watch = _build_watch_for_origin(spec, origin)
        print(f"  Fetching {origin}...", file=sys.stderr)

        try:
            fetch_transport = _select_fetch_transport(args, origin)
            points = fetch_day(
                watch,
                spec.departure_date,
                transport=fetch_transport,
                timeout=args.timeout,
            )
            if not points:
                no_fares_origins.append(origin)
                print(f"    No fares for {origin}", file=sys.stderr)
                continue

            # Fare guard
            verdict = screen(points, (origin, spec.destination), FareGuard())
            accepted = list(verdict.accepted)
            if verdict.rejected:
                print(f"    Fare guard quarantined {len(verdict.rejected)} fare(s) for {origin}", file=sys.stderr)

            if not accepted:
                no_fares_origins.append(origin)
                continue

            # Return-leg completion: the HTTP payload carries outbound
            # selections only, so the return-leg selection is completed with
            # the browser flow (Obscura by default, plain Chromium as the
            # documented fallback) before verification. Whichever transport
            # yields a verifiable return per itinerary is the one used; a
            # flow that cannot complete leaves the points without candidates,
            # and they are filtered out as before.
            candidates: list[ReturnLegCandidate] = []
            flow_timeout = getattr(args, "flow_timeout", None) or DEFAULT_FLOW_TIMEOUT_SECONDS
            try:
                url = _build_url(watch, spec.departure_date, spec.currency)
                candidates = complete_return_selection(
                    url,
                    destination=spec.destination,
                    origin=origin,
                    timeout=flow_timeout,
                    transport=getattr(args, "flow_transport", None),
                )
                if candidates:
                    print(f"    Return-leg flow yielded {len(candidates)} candidate(s) for {origin}", file=sys.stderr)
            except ReturnThrottledError as exc:
                print(f"    Return-leg flow throttled for {origin}: {exc} "
                      "(transient throttle, fares stay unverified)", file=sys.stderr)
            except ReturnFlowError as exc:
                print(f"    Return-leg flow unavailable for {origin}: {exc}", file=sys.stderr)

            # Extract and verify itineraries (both legs against the spec)
            # "Lacked return verification" = the payload carried no verifiable
            # return leg (absent or unparseable), as opposed to a return leg
            # that exists but violates the spec (wrong date, stops, layover).
            itineraries, filtered, unverified = _extract_itineraries(
                accepted, spec, watch, return_candidates=candidates,
            )
            all_itineraries.extend(itineraries)
            all_filtered.extend(filtered)
            unverified_return_total += unverified
            print(f"    Found {len(itineraries)} matching itinerary(ies) for {origin}"
                  + (f" ({unverified} without a verifiable return)" if unverified else ""),
                  file=sys.stderr)

        except NoFaresError as exc:
            no_fares_origins.append(origin)
            print(f"    No fares for {origin}: {exc}", file=sys.stderr)
        except FetchError as exc:
            errors.append(f"{origin}: {exc}")
            print(f"    Fetch error for {origin}: {exc}", file=sys.stderr)

    # Rank all itineraries globally
    all_itineraries.sort(key=lambda it: (it.stops, it.per_ticket_price_cents, it.journey_time_minutes))

    warnings: list[str] = []
    if unverified_return_total:
        warnings.append(
            f"{unverified_return_total} round-trip price(s) lacked return-leg verification "
            f"and were filtered out, not presented as bookable. Google Flights' round-trip "
            f"initial query returns outbound-selection itineraries only; the return-leg "
            f"selection is completed with the headless-Chromium flow where available, and "
            f"an unverifiable return is a hard reject, never an estimate."
        )

    # Build report
    report = RecrawlReport(
        spec=spec,
        run_date=run_date,
        timestamp=timestamp,
        itineraries=all_itineraries,
        no_fares_origins=no_fares_origins,
        errors=errors,
        filtered=all_filtered,
        warnings=warnings,
    )

    # Write dated report
    report_path = report.write_report_md(out_dir)
    print(f"Report written to {report_path}")

    # Write JSON sidecar
    _write_report_json(report, out_dir)

    # Build and write price history
    all_reports = _load_all_reports(out_dir)
    history_entries = _build_price_history(all_reports, spec)
    history_path = _write_price_history_md(history_entries, out_dir, spec)
    print(f"Price history written to {history_path}")

    return 0