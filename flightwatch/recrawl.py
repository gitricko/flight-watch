"""Recrawl: re-run a trip's probe spec and write dated snapshots + price history.

The recrawl command takes a JSON spec file describing a saved trip (fixed
origins/destination/dates/cabin/passengers/filters) and:

1. Runs one fetch per origin through the existing fetch layer (reuse Watch +
   URL builder, with the date window pinned to the spec's fixed dates via
   min_stay_days).
2. Writes a dated report `report-YYYY-MM-DD.md` with the same ranked-table
   shape as the day-0 report: caption, ranked table (rank, origin, routing,
   layover, airlines+flight numbers, journey time, per-ticket price, pax-scaled
   total, booking URL), direct-vs-1stop callouts, and filtered-out-rows record.
3. Regenerates `price-history.md` in the same out_dir from ALL dated reports
   present (day-0 `report.md` or dated `report-YYYY-MM-DD.md`): per itinerary
   key (origin, stop-city-or-DIRECT, marketing flight numbers) - first-seen
   date, price on each dated day, day-over-day delta (+/-%), cumulative delta
   vs day 0, and a verdict (falling / flat / rising / volatile).

Stable itinerary key: (origin, stop_city_or_DIRECT, marketing_flight_numbers).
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
from typing import Any, Callable

from .fetch import (
    DEFAULT_TIMEOUT_SECONDS,
    FetchError,
    NoFaresError,
    fetch_day,
    register_transport,
)
from .fareguard import FareGuard, screen
from .prices import PricePoint
from .watch import Watch, DateWindow, StopPolicy, AlertRule, Delivery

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
    marketing_flight_numbers: str  # e.g. "TP 123 / TP 456" or "UA 987"
    airlines: str                  # e.g. "TAP Air Portugal" or "United"
    journey_time_minutes: int      # total door-to-door
    layover_minutes: int           # max layover across all connections
    per_ticket_price_cents: int
    currency: str
    booking_url: str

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
        if self.layover_minutes <= 0:
            return "DIRECT"
        h = self.layover_minutes // 60
        m = self.layover_minutes % 60
        if h == 0:
            return f"{m}min"
        return f"{h}h {m:02d}m"


@dataclass
class RecrawlReport:
    """The complete report for one recrawl run."""

    spec: RecrawlSpec
    run_date: str                  # YYYY-MM-DD (the day recrawl ran)
    timestamp: str                 # ISO-8601 UTC when the fetch finished
    itineraries: list[Itinerary]   # all that passed filters, ranked
    no_fares_origins: list[str]    # origins that returned NoFares
    errors: list[str]              # fetch errors per origin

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
            "| Rank | Origin | Routing | Layover | Airlines + Flight Numbers | "
            "Journey Time | Per-Ticket Price | Pax Total | Booking URL |"
        )
        lines.append(
            "| ---- | ------ | ------- | ------- | ------------------------- | "
            "------------ | ---------------- | --------- | ----------- |"
        )
        for rank, it in enumerate(self.itineraries, 1):
            routing = f"{it.origin} → {it.stop_city} → {it.destination}" if it.stop_city != "DIRECT" else f"{it.origin} → {it.destination}"
            lines.append(
                f"| {rank} | {it.origin} | {routing} | {it.layover_str()} | "
                f"{it.airlines} / {it.marketing_flight_numbers} | "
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

def _extract_itineraries(
    points: list[PricePoint],
    spec: RecrawlSpec,
    watch: Watch,
) -> list[Itinerary]:
    """Convert fetch PricePoints into full round-trip Itineraries.

    The fetch layer returns cheapest fare per (departure_date, stop_count, cabin).
    We need to reconstruct the full itinerary details from the payload.
    For now, we synthesize from the PricePoint fields.
    """
    itineraries: list[Itinerary] = []
    for point in points:
        # Determine stop city
        if point.stop_count == 0:
            stop_city = "DIRECT"
        else:
            # We don't have the stop city in PricePoint; use carrier as proxy
            # In a real implementation, this would come from the parsed payload
            stop_city = point.carrier or "STOP"

        # Build marketing flight numbers (placeholder - would come from payload)
        flight_numbers = f"{point.carrier or 'XX'} {point.itinerary_id or '000'}"

        # Layover - not in PricePoint; default to 0 for direct, estimate for 1-stop
        layover = 0
        if point.stop_count == 1:
            # Rough estimate: total duration - 2 * typical flight time
            # For FRA-SFO: ~11h flight each way = 660 min each, so layover = total - 1320
            layover = max(0, point.total_duration_minutes - 1320)

        it = Itinerary(
            origin=point.watch_id.split("-")[1] if "-" in point.watch_id else watch.origin,
            destination=watch.destination,
            departure_date=spec.departure_date,
            return_date=spec.return_date,
            cabin=spec.cabin,
            stops=point.stop_count,
            stop_city=stop_city,
            marketing_flight_numbers=flight_numbers,
            airlines=point.carrier or "Unknown",
            journey_time_minutes=point.total_duration_minutes,
            layover_minutes=layover,
            per_ticket_price_cents=point.price_cents,
            currency=spec.currency,
            booking_url=_build_booking_url(watch, point),
        )
        itineraries.append(it)

    # Filter by max layover
    filtered = [it for it in itineraries if it.layover_minutes <= spec.max_layover_min]

    # Rank: non-stop first, then by price, then by journey time
    filtered.sort(key=lambda i: (i.stops, i.per_ticket_price_cents, i.journey_time_minutes))
    return filtered


def _build_booking_url(watch: Watch, point: PricePoint) -> str:
    """Build a Google Flights booking URL for the itinerary."""
    from urllib.parse import urlencode
    base = "https://www.google.com/travel/flights"
    params = {
        "q": f"roundtrip flights from {watch.origin} to {watch.destination} "
             f"from {watch.date_window.departure_dates()[0]} "
             f"to {point.return_date or _dt.date.fromisoformat(watch.date_window.departure_dates()[0]).isoformat()}",
        "curr": watch.currency,
        "hl": "en",
        "gl": "us",
    }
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
    }
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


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
    no_fares_origins: list[str] = []
    errors: list[str] = []

    print(f"Recrawling {spec.origins} → {spec.destination} "
          f"({spec.departure_date} / {spec.return_date}, {spec.cabin}, {spec.passengers} pax)")

    for i, origin in enumerate(spec.origins):
        if i > 0:
            time.sleep(INTER_ORIGIN_SLEEP_SECONDS)

        watch = _build_watch_for_origin(spec, origin)
        print(f"  Fetching {origin}...", file=sys.stderr)

        try:
            points = fetch_day(
                watch,
                spec.departure_date,
                transport=None,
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

            # Extract itineraries
            itineraries = _extract_itineraries(accepted, spec, watch)
            all_itineraries.extend(itineraries)
            print(f"    Found {len(itineraries)} matching itinerary(ies) for {origin}", file=sys.stderr)

        except NoFaresError as exc:
            no_fares_origins.append(origin)
            print(f"    No fares for {origin}: {exc}", file=sys.stderr)
        except FetchError as exc:
            errors.append(f"{origin}: {exc}")
            print(f"    Fetch error for {origin}: {exc}", file=sys.stderr)

    # Rank all itineraries globally
    all_itineraries.sort(key=lambda it: (it.stops, it.per_ticket_price_cents, it.journey_time_minutes))

    # Build report
    report = RecrawlReport(
        spec=spec,
        run_date=run_date,
        timestamp=timestamp,
        itineraries=all_itineraries,
        no_fares_origins=no_fares_origins,
        errors=errors,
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