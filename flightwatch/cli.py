#!/usr/bin/env python3
"""flightwatch CLI: the poller, the canary, the summary, and the clear command.

Every command is offline-safe except `poll`, `canary`, and `smoke`, which make
network calls; each of those wraps every live probe in a timeout.

    python3 -m flightwatch.cli poll   --watch watches/fra-sfo.yaml [--days N]
    python3 -m flightwatch.cli canary --watch watches/fra-sfo.yaml
    python3 -m flightwatch.cli smoke  --watch watches/fra-sfo.yaml [--days N]
    python3 -m flightwatch.cli summary --watch watches/fra-sfo.yaml
    python3 -m flightwatch.cli alerts  --watch watches/fra-sfo.yaml
    python3 -m flightwatch.cli clear  --watch watches/fra-sfo.yaml
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import sys
from pathlib import Path

from . import __version__
from .alerts import (
    deliver,
    deliver_captain_hold,
    evaluate,
    now_iso,
    record_and_deliver,
)
from .fareguard import implausible_prices, quarantine_line, screen
from .fetch import DEFAULT_TIMEOUT_SECONDS, FetchError, NoFaresError, canary_fetch, fetch
from .prices import PricePoint
from .recrawl import cmd_recrawl, RecrawlSpec
from .store import Store, StoreError
from .watch import Watch, WatchError, dump_watch, load_watch

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STORE = os.environ.get(
    "FLIGHTWATCH_DB", str(REPO_ROOT / "data" / "prices.db")
)
DEFAULT_WATCH_DIR = REPO_ROOT / "watches"


def _store(path: str) -> Store:
    return Store(path)


def _load(path: str) -> Watch:
    return load_watch(path)


# --- poll --------------------------------------------------------------------


def cmd_poll(args: argparse.Namespace) -> int:
    watch = _load(args.watch)
    store = _store(args.store)
    started = now_iso()
    fetched: list[PricePoint] = []
    errors: list[str] = []
    canary_ok = False

    # The canary runs FIRST: if the source stopped returning a sane structured
    # payload, every downstream number would be built on a broken fetch, so the
    # poll is loud rather than silent.
    try:
        canary = canary_fetch(watch, timeout=args.timeout)
        canary_ok = canary.alive
    except FetchError as exc:
        errors.append(f"canary: {exc}")
        canary_ok = False
        print(f"CANARY FAILED: {exc}", file=sys.stderr)

    if not args.canary_only and (canary_ok or args.force):
        try:
            fetched, empty_days = fetch(
                watch,
                days=args.days,
                timeout=args.timeout,
                progress=(lambda d: print(f"  fetched {d}", file=sys.stderr))
                if args.verbose
                else None,
            )
            if empty_days:
                print(
                    f"  no fares on {len(empty_days)} day(s) (source alive): "
                    f"{', '.join(empty_days[:4])}"
                    + ("..." if len(empty_days) > 4 else ""),
                    file=sys.stderr,
                )
        except FetchError as exc:
            fetched = []
            errors.append(f"fetch: {exc}")

    # The fare guard sits at the fetch/store boundary: a candidate that carries
    # the placeholder signature (Rule 1) and its corroborating tell (Rule 2)
    # is refused before it is ever stored, so it can never become an
    # all-time low or page the captain. Every refusal is quarantined loudly.
    accepted: list[PricePoint] = []
    quarantined = 0
    if fetched:
        verdict = screen(fetched, (watch.origin, watch.destination), watch.fare_guard)
        accepted = list(verdict.accepted)
        if verdict.rejected:
            quarantined = store.record_quarantine(
                watch.watch_id, now_iso(), verdict.rejected, now_iso()
            )
            line = quarantine_line(verdict)
            if line:
                print(f"  {line}", file=sys.stderr)
                errors.append(
                    f"fare guard held {len(verdict.rejected)} fare(s) in quarantine"
                )

    appended = store.append_points(accepted) if accepted else 0

    evaluated = evaluate(watch, store, accepted, now_iso()) if accepted else []
    delivered = record_and_deliver(
        watch, store, evaluated, dry_run=args.no_deliver
    ) if evaluated else []
    if evaluated and not delivered and not args.no_deliver:
        errors.append("alerts raised but delivery failed; they are recorded and retry")

    finished = now_iso()
    run_id = store.record_poll_run(
        watch.watch_id,
        started,
        finished,
        days_fetched=args.days or watch.date_window.days,
        points=appended,
        errors="; ".join(errors),
        canary_ok=canary_ok,
        alerts=len(delivered),
    )

    if args.summary_file or watch.delivery.summary_file:
        write_summary(watch, store, run_id)

    counts = store.counts(watch.watch_id)
    print(
        f"poll {watch.watch_id}: days={len({p.departure_date for p in accepted})} "
        f"points={appended} quarantined={quarantined} "
        f"canary={'ok' if canary_ok else 'FAILED'} "
        f"alerts={len(delivered)} stored_total={counts['points']} "
        f"open_alerts={counts['open_alerts']}"
    )
    if errors:
        for err in errors:
            print(f"  error: {err}", file=sys.stderr)
    for alert, channels in delivered:
        print(f"  ALERT {alert.headline()}")
        for channel in channels:
            print(f"    delivered via {channel}")
    store.close()
    return 0 if canary_ok else 3


# --- canary ------------------------------------------------------------------


def cmd_canary(args: argparse.Namespace) -> int:
    watch = _load(args.watch)
    try:
        result = canary_fetch(watch, timeout=args.timeout)
    except FetchError as exc:
        print(f"canary FAILED: {exc}", file=sys.stderr)
        return 3
    if args.json:
        print(
            json.dumps(
                {
                    "alive": result.alive,
                    "detail": result.detail,
                    "points": [p.to_dict() for p in result.points],
                    "price_grid": [list(x) for x in result.price_grid],
                },
                indent=2,
            )
        )
    else:
        if result.alive:
            print(f"canary OK: {watch.watch_id} - {result.detail}")
            for point in result.points:
                print(
                    f"  {point.departure_date} {point.stop_count}-stop "
                    f"{point.cabin} {point.price_cents / 100:.0f} {point.currency}"
                    f" via {point.carrier}"
                )
        else:
            print(f"canary FAILED: {watch.watch_id} - {result.detail}", file=sys.stderr)
    return 0 if result.alive else 3


# --- smoke -------------------------------------------------------------------


def cmd_smoke(args: argparse.Namespace) -> int:
    """One live run, written as JSON evidence, for the captain to inspect.

    Not part of the offline test loop: this is the documented by-hand smoke.
    """
    watch = _load(args.watch)
    store = _store(args.store)
    started = now_iso()
    try:
        points, empty_days = fetch(watch, days=args.days, timeout=args.timeout)
    except FetchError as exc:
        print(f"smoke FAILED: {exc}", file=sys.stderr)
        store.close()
        return 3
    # The fare guard runs on the smoke path too: a placeholder quote must not
    # be stored on the captain's evidence run either.
    verdict = screen(points, (watch.origin, watch.destination), watch.fare_guard)
    accepted = list(verdict.accepted)
    quarantined = (
        store.record_quarantine(watch.watch_id, now_iso(), verdict.rejected, now_iso())
        if verdict.rejected
        else 0
    )
    appended = store.append_points(accepted)
    evaluated = evaluate(watch, store, accepted, now_iso())
    finished = now_iso()
    evidence = {
        "watch": watch.watch_id,
        "started_at": started,
        "finished_at": finished,
        "days_requested": args.days,
        "days_with_fares": len({p.departure_date for p in accepted}),
        "days_without_fares": empty_days,
        "points_appended": appended,
        "quarantined": quarantined,
        "quarantined_fares": [r.to_dict() for r in verdict.rejected],
        "fatest_days": [
            p.to_dict()
            for p in sorted(accepted, key=lambda p: p.price_cents)[: args.top]
        ],
        "alerts": [a.to_dict() for a in evaluated],
        "captured_at": finished,
    }
    out = Path(args.out) if args.out else None
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(json.dumps(evidence, indent=2))
    print(f"smoke evidence written to {out}" if out else "smoke evidence (stdout only)")
    if quarantined:
        print(
            f"  fare guard: {quarantined} fare(s) quarantined as placeholder "
            f"(not stored, cannot be an all-time low)"
        )
    store.close()
    return 0 if accepted else 3


# --- summary / alerts / clear ------------------------------------------------


def cmd_summary(args: argparse.Namespace) -> int:
    watch = _load(args.watch)
    store = _store(args.store)
    text = render_summary(watch, store)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"summary written to {args.out}")
    else:
        print(text)
    store.close()
    return 0


def render_summary(watch: Watch, store: Store) -> str:
    counts = store.counts(watch.watch_id)
    # Rule 4: the summary's lows and the cheapest-upcoming table are quoted over
    # bookable fares only - placeholder prices already quarantined (legacy rows
    # included) are dropped, so the monitor never headlines an unbookable fare.
    excluded = implausible_prices(
        store.points_for_watch(watch.watch_id),
        (watch.origin, watch.destination),
        watch.fare_guard,
    )
    upcoming = store.cheapest_upcoming(
        watch.watch_id, max_stops=watch.stop_policy.max_stops,
        exclude_prices=excluded,
    )
    low = store.all_time_low(
        watch.watch_id, exclude_prices=excluded,
    )
    open_rows = store.open_alerts(watch.watch_id)
    recent = store.recent_low(
        watch.watch_id, watch.alert.recent_window_days, exclude_prices=excluded,
    )
    lines = [
        f"# flightwatch summary - {watch.watch_id}",
        "",
        f"route:      {watch.origin} -> {watch.destination} ({watch.trip}, {watch.mode})",
        f"cabins:     {', '.join(watch.cabins)}",
        f"stops:      <= {watch.stop_policy.max_stops}"
        + (" (non-stop preferred)" if watch.stop_policy.prefer_nonstop else ""),
        f"min stay:   {watch.min_stay_days} day(s)"
        + (
            f", return flexibility {watch.return_flexibility_days[0]}-"
            f"{watch.return_flexibility_days[1]} day(s) after departure"
            if watch.return_flexibility_days[1]
            else ""
        ),
        f"currency:   {watch.currency} (from origin)",
        f"look-ahead: {watch.date_window.days} days"
        + (
            f", stretchable to {watch.date_window.max_days}"
            if watch.date_window.max_days
            else ""
        ),
        f"interval:   every {watch.interval_hours}h",
        f"updated:    {now_iso()}",
        "",
        "## state",
        "",
        f"stored points:     {counts['points']} over {counts['distinct_days']} departure day(s)"
        + (
            f", {counts['quarantined']} quarantined"
            if counts["quarantined"]
            else ""
        ),
        f"all-time low:      "
        + (
            f"{low.price_cents / 100:.2f} {low.currency} on {low.departure_date} "
            f"({low.stop_count}-stop, {low.cabin})"
            if low
            else "none yet"
        ),
        f"recent low ({watch.alert.recent_window_days}d): "
        + (
            f"{recent.price_cents / 100:.2f} {recent.currency} on {recent.departure_date}"
            if recent
            else "none yet"
        ),
        f"open alerts:       {len(open_rows)}",
        "",
    ]
    if excluded:
        lines += ["## held back as implausible", ""]
        for price, reason in sorted(excluded.items()):
            lines.append(
                f"- {price / 100:.2f} {watch.currency}: excluded from every low - "
                f"{reason}"
            )
        rows = store.quarantine(watch.watch_id, limit=10)
        if rows:
            lines.append("")
            lines.append("recently quarantined (newest first):")
            for row in rows:
                lines.append(
                    f"- {row['quarantined_at']} {row['departure_date']} "
                    f"{row['stop_count']}-stop {row['cabin']} "
                    f"{row['price_cents'] / 100:.2f} {row['currency']}: "
                    f"{row['rule']}"
                )
        lines.append("")
    if upcoming:
        lines += ["## cheapest upcoming", ""]
        lines.append("| departure | stops | cabin | fare | carrier | captured |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for point in upcoming:
            lines.append(
                f"| {point.departure_date} | {point.stop_count} | {point.cabin} | "
                f"{point.price_cents / 100:.0f} {point.currency} | "
                f"{point.carrier or '-'} | {point.captured_at} |"
            )
        lines.append("")
    if open_rows:
        lines += ["## open alerts (repeat until cleared)", ""]
        for row in open_rows:
            lines.append(
                f"- {row['raised_at']} {row['rule']} {row['departure_date']} "
                f"{row['stop_count']}-stop {row['cabin']} "
                f"{row['price_cents'] / 100:.0f} {row['currency']}"
            )
        lines.append("")
    runs = store.poll_runs(watch.watch_id, limit=5)
    if runs:
        lines += ["## recent poll runs", ""]
        for row in runs:
            lines.append(
                f"- {row['started_at']} days={row['days_fetched']} "
                f"points={row['points']} canary={'ok' if row['canary_ok'] else 'FAILED'} "
                f"alerts={row['alerts']}"
                + (f" errors={row['errors']}" if row["errors"] else "")
            )
        lines.append("")
    return "\n".join(lines) + "\n"


def write_summary(watch: Watch, store: Store, run_id: int) -> None:
    target = watch.delivery.summary_file
    if not target:
        return
    path = Path(target)
    if not path.is_absolute():
        path = REPO_ROOT / target
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_summary(watch, store), encoding="utf-8")


def cmd_alerts(args: argparse.Namespace) -> int:
    watch = _load(args.watch)
    store = _store(args.store)
    rows = store.all_alerts(watch.watch_id)
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "id": r["id"],
                        "watch_id": r["watch_id"],
                        "raised_at": r["raised_at"],
                        "cleared_at": r["cleared_at"],
                        "rule": r["rule"],
                        "departure_date": r["departure_date"],
                        "stop_count": r["stop_count"],
                        "cabin": r["cabin"],
                        "price_cents": r["price_cents"],
                        "currency": r["currency"],
                        "pct_below_recent": r["pct_below_recent"],
                        "delivery": r["delivery"],
                    }
                    for r in rows
                ],
                indent=2,
            )
        )
    else:
        print(f"alerts for {watch.watch_id}: {len(rows)}")
        for row in rows:
            state = "OPEN" if not row["cleared_at"] else f"cleared {row['cleared_at']}"
            print(
                f"  [{state}] {row['raised_at']} {row['rule']} "
                f"{row['departure_date']} {row['stop_count']}-stop {row['cabin']} "
                f"{row['price_cents'] / 100:.0f} {row['currency']}"
            )
    store.close()
    return 0


def cmd_clear(args: argparse.Namespace) -> int:
    """Clear open alerts, and release the captain-held reminder with it.

    The captain's word is what closes a reminder: this command marks the alerts
    cleared locally and, when a captain-hold task id is configured, invokes the
    captain's own `answer --release` path is a captain-owned act, so this
    command only records the local clear and prints the release command for the
    captain to run.
    """
    watch = _load(args.watch)
    store = _store(args.store)
    cleared = store.clear_alerts(watch.watch_id, now_iso())
    task = watch.delivery.captain_hold_task or f"flightwatch-alert-{watch.watch_id}"
    print(f"cleared {cleared} open alert(s) for {watch.watch_id}")
    print(
        "the captain's word is what stops the repeating reminder. When the base"
        " alert id has been held, the delivered id is the one shown by"
    )
    print(
        f"  python3 -m flightwatch.cli alerts --watch {args.watch}"
    )
    print("and the reminder drops with the captain's own held-answer path:")
    print(
        f"  echo '<the captain's words>' > decision.txt && "
        f"bin/fm-captain-hold.sh answer <task-id> --decision-file decision.txt --release"
    )
    print(f"(base task id for this watch: {task})")
    store.close()
    return 0


# --- watch validation / doctor ----------------------------------------------


def cmd_check(args: argparse.Namespace) -> int:
    """Validate a watch file (or every watch file in a directory)."""
    paths: list[Path] = []
    target = Path(args.watch)
    if target.is_dir():
        paths = sorted(p for p in target.glob("*.y*ml"))
    else:
        paths = [target]
    failures = 0
    for path in paths:
        try:
            watch = load_watch(path)
            store_info = ""
            print(f"OK   {path} -> {watch.watch_id} ({watch.origin}->{watch.destination}){store_info}")
        except (WatchError, StoreError) as exc:
            failures += 1
            print(f"FAIL {path}: {exc}", file=sys.stderr)
    return 1 if failures else 0


def cmd_show(args: argparse.Namespace) -> int:
    watch = _load(args.watch)
    print(dump_watch(watch), end="")
    return 0


# --- argument parsing --------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="flightwatch",
        description="local flight-price watch (MVP)",
    )
    parser.add_argument("--version", action="version", version=f"flightwatch {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser, store_default: str) -> None:
        p.add_argument("--watch", required=True, help="path to a watch YAML/JSON file")
        p.add_argument("--store", default=store_default, help="SQLite store path")

    poll = sub.add_parser("poll", help="fetch, store, and evaluate alerts for a watch")
    add_common(poll, DEFAULT_STORE)
    poll.add_argument("--days", type=int, default=None, help="cap the days fetched")
    poll.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    poll.add_argument("--verbose", action="store_true")
    poll.add_argument("--summary-file", default="", help="also write a summary here")
    poll.add_argument(
        "--canary-only",
        action="store_true",
        help="run the canary only, do not fetch the window",
    )
    poll.add_argument(
        "--no-deliver",
        action="store_true",
        help=(
            "record any raised alert in the store but skip the live delivery "
            "channels (no captain-hold task, no summary write); for tests and "
            "offline dry runs"
        ),
    )
    poll.add_argument(
        "--force",
        action="store_true",
        help="fetch the window even when the canary failed (diagnostics only)",
    )
    poll.set_defaults(func=cmd_poll)

    canary = sub.add_parser("canary", help="one representative fetch; loud on breakage")
    add_common(canary, DEFAULT_STORE)
    canary.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    canary.add_argument("--json", action="store_true")
    canary.set_defaults(func=cmd_canary)

    smoke = sub.add_parser("smoke", help="live smoke run with JSON evidence")
    add_common(smoke, DEFAULT_STORE)
    smoke.add_argument("--days", type=int, default=3)
    smoke.add_argument("--top", type=int, default=5)
    smoke.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    smoke.add_argument("--out", default="", help="evidence file path")
    smoke.set_defaults(func=cmd_smoke)

    summary = sub.add_parser("summary", help="render the human-readable summary")
    add_common(summary, DEFAULT_STORE)
    summary.add_argument("--out", default="")
    summary.set_defaults(func=cmd_summary)

    alerts = sub.add_parser("alerts", help="list alert records for a watch")
    add_common(alerts, DEFAULT_STORE)
    alerts.add_argument("--json", action="store_true")
    alerts.set_defaults(func=cmd_alerts)

    clear = sub.add_parser("clear", help="clear open alerts for a watch")
    add_common(clear, DEFAULT_STORE)
    clear.set_defaults(func=cmd_clear)

    check = sub.add_parser("check", help="validate watch file(s) against the schema")
    check.add_argument("--watch", required=True, help="watch file or a directory")
    check.set_defaults(func=cmd_check)

    show = sub.add_parser("show", help="print the normalised watch config")
    add_common(show, DEFAULT_STORE)
    show.set_defaults(func=cmd_show)

    recrawl = sub.add_parser("recrawl", help="re-run a saved trip spec and write dated report + price history")
    recrawl.add_argument("--spec", required=True, help="JSON spec file for the saved trip")
    recrawl.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    recrawl.add_argument("--flow-timeout", type=float, default=None,
                         help="max seconds for the browser return-leg flow per origin")
    recrawl.add_argument("--transport", default=None, choices=("http_json", "chromium", "obscura"),
                         help="browser transport (default: obscura when its CDP endpoint is reachable, "
                              "plain chromium/http_json otherwise; also FLIGHTWATCH_TRANSPORT)")
    recrawl.add_argument("--flow-transport", default=None, choices=("chromium", "obscura"),
                         help="transport for the return-leg browser flow (default: obscura with "
                              "chromium fallback; also FLIGHTWATCH_FLOW_TRANSPORT)")
    recrawl.add_argument("--proxy", default=None,
                         help="residential SOCKS5 endpoint for the obscura serve invocation, "
                              "e.g. socks5://USER:PASS@HOST:PORT (also from FLIGHTWATCH_OBSCURA_PROXY "
                              "or OBSCURA_PROXY). Read from configuration only - never a default; "
                              "credentials are never written to a report, spec, or tracked file.")
    recrawl.set_defaults(func=cmd_recrawl)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (WatchError, StoreError) as exc:
        print(f"flightwatch: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())