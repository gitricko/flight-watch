"""Alert engine: evaluate a watch's rule against a poll, then deliver it.

Two trigger rules for watch #1:
- `new_all_time_low`: the captured cheapest fare beats every forward-dated fare
  ever stored for this watch.
- `drop_below_recent_low`: it falls at least `recent_drop_percent` below the
  recent low over `recent_window_days`.

Two delivery channels, both mandatory per the captain's settled default:
- `captain_hold` - a durable firstmate captain-held reminder, the same
  mechanism the property-tax / ICA personal reminders use, which repeats until
  the captain clears it (firstmate answers and releases the hold).
- `summary_file` - a persistent human-readable monitor log/summary the captain
  can read directly, kept current by the flightwatch monitor lane.

No third channel is invented: the captain-hold path shells out to the
existing `bin/fm-captain-hold.sh hold`, and the summary path is one file.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .prices import PricePoint
from .store import Store
from .watch import AlertRule, Watch

FIRSTMATE_HOME = os.environ.get(
    "FIRSTMATE_HOME", "/config/Documents/_code/firstmate-codespace"
)
_REPO_ROOT = Path(__file__).resolve().parent.parent
CAPTAIN_HOLD_BIN = os.environ.get(
    "FM_CAPTAIN_HOLD_BIN", f"{FIRSTMATE_HOME}/bin/fm-captain-hold.sh"
)
CAPTAIN_HOLD_TIMEOUT = 60


class AlertError(RuntimeError):
    """An alert could not be evaluated or delivered."""


@dataclass(frozen=True)
class Alert:
    """One raised alert for one watch."""

    watch_id: str
    rule: str
    raised_at: str
    departure_date: str
    stop_count: int
    cabin: str
    price_cents: int
    currency: str
    all_time_low_cents: int | None = None
    recent_low_cents: int | None = None
    pct_below_recent: float | None = None
    detail: str = ""
    delivery: tuple[str, ...] = ()

    def headline(self) -> str:
        money = f"{self.price_cents / 100:.0f} {self.currency}"
        where = f"{self.watch_id} on {self.departure_date} ({self.stop_count}-stop, {self.cabin})"
        if self.rule == "new_all_time_low":
            return f"NEW ALL-TIME LOW {money} - {where}"
        pct = "" if self.pct_below_recent is None else f" (-{self.pct_below_recent:.0f}%)"
        return f"PRICE DROP{pct} {money} - {where}"

    def body(self) -> str:
        lines = [
            self.headline(),
            "",
            f"watch:    {self.watch_id}",
            f"depart:   {self.departure_date}",
            f"stops:    {self.stop_count}",
            f"cabin:    {self.cabin}",
            f"fare:     {self.price_cents / 100:.2f} {self.currency}",
            f"captured: {self.raised_at}",
            f"rule:     {self.rule}",
        ]
        if self.all_time_low_cents is not None:
            lines.append(f"prior all-time low: {self.all_time_low_cents / 100:.2f} {self.currency}")
        if self.recent_low_cents is not None:
            lines.append(f"recent low: {self.recent_low_cents / 100:.2f} {self.currency}")
        if self.pct_below_recent is not None:
            lines.append(f"below recent low by: {self.pct_below_recent:.1f}%")
        if self.delivery:
            lines.append(f"delivered: {', '.join(self.delivery)}")
        if self.detail:
            lines.append("")
            lines.append(self.detail)
        lines.append("")
        lines.append(
            "This alert repeats until it is cleared. Ask the captain to clear it "
            "once the fare is acknowledged or booked elsewhere."
        )
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "watch_id": self.watch_id,
            "rule": self.rule,
            "raised_at": self.raised_at,
            "departure_date": self.departure_date,
            "stop_count": self.stop_count,
            "cabin": self.cabin,
            "price_cents": self.price_cents,
            "currency": self.currency,
            "all_time_low_cents": self.all_time_low_cents,
            "recent_low_cents": self.recent_low_cents,
            "pct_below_recent": self.pct_below_recent,
            "detail": self.detail,
            "delivery": list(self.delivery),
        }


# --- evaluation --------------------------------------------------------------


def _pct_below(new: int, old: int) -> float:
    if old <= 0:
        return 100.0
    return max(0.0, (old - new) / old * 100.0)


def evaluate(
    watch: Watch,
    store: Store,
    points: list[PricePoint],
    captured_at: str,
    poll_start: str | None = None,
) -> list[Alert]:
    """Evaluate the watch's alert rule against a poll's price points.

    First-poll baseline: when the store has no history captured before this
    poll, the whole poll is the baseline - one watch-level alert recording
    the cheapest fare seen, not one per (day, stops, cabin) key. From the
    second poll on, a point triggers when it beats the prior all-time low
    (`new_all_time_low`) or falls far enough below the recent low
    (`drop_below_recent_low`), and an open alert for the same (rule, day,
    cabin) suppresses the duplicate - the reminder repeats through the open
    captain-hold instead of minting new records.

    Quarantine-aware (the fare guard's Rule 4): the store's legacy rows can
    still hold placeholder prices captured before the guard existed, so the
    baseline the alert is measured against and the recent-low denominator are
    re-screened against the guard's signature test and the placeholder prices
    are dropped - a placeholder can never be the "prior low" a new alert is
    compared to.
    """
    rule: AlertRule = watch.alert
    if not points:
        return []
    cabins = set(watch.cabins)
    if poll_start is None:
        poll_start = min(p.captured_at for p in points)
    excluded_prices = _excluded_prices(store, watch)
    open_keys = {
        (
            str(r["rule"]),
            str(r["departure_date"]),
            str(r["cabin"]),
        )
        for r in store.open_alerts(watch.watch_id)
    }

    # First-capture baseline: one alert for the watch, not one per key. From
    # the second poll on, history exists, so this branch never runs again and
    # the real trigger logic below takes over.
    if store.count_points_before(watch.watch_id, poll_start) == 0:
        cheapest = min(
            (p for p in points if p.cabin in cabins and p.price_cents > 0),
            key=lambda p: p.price_cents,
            default=None,
        )
        if cheapest is None:
            return []
        return [
            Alert(
                watch_id=watch.watch_id,
                rule=rule.rule,
                raised_at=captured_at,
                departure_date=cheapest.departure_date,
                stop_count=cheapest.stop_count,
                cabin=cheapest.cabin,
                price_cents=cheapest.price_cents,
                currency=cheapest.currency,
                detail=(
                    "first capture: baseline recorded, no history yet - "
                    "alerts trigger on a new all-time low from here on"
                ),
            )
        ]

    raised: list[Alert] = []
    for point in points:
        if point.cabin not in cabins:
            continue
        prior_low = _low_before(
            store, watch.watch_id, point.cabin, point.stop_count, poll_start,
            excluded_prices,
        )
        recent = store.recent_low(
            watch.watch_id, rule.recent_window_days, cabin=point.cabin,
            exclude_prices=excluded_prices,
        )

        should_raise = False
        detail = ""
        pct_recent: float | None = None
        all_time_low_cents = prior_low.price_cents if prior_low else None

        if rule.rule == "new_all_time_low":
            if prior_low is None:
                # No prior low on this exact key yet (a new key in the history)
                # - the first capture of it cannot be a "new low" against
                # itself, so nothing fires until a later poll beats it.
                should_raise = False
            elif point.price_cents < prior_low.price_cents:
                should_raise = True
                detail = (
                    f"below the previous all-time low of "
                    f"{prior_low.price_cents / 100:.2f} {prior_low.currency}"
                )
        else:  # drop_below_recent_low
            if recent is not None:
                pct_recent = _pct_below(point.price_cents, recent.price_cents)
                if pct_recent >= rule.recent_drop_percent:
                    should_raise = True
                    detail = (
                        f"{pct_recent:.1f}% below the recent low of "
                        f"{recent.price_cents / 100:.2f} {recent.currency}"
                    )
            elif point.price_cents > 0:
                should_raise = True
                detail = "first price captured for this watch"

        if not should_raise:
            continue
        key = (rule.rule, point.departure_date, point.cabin)
        if key in open_keys:
            continue

        alert = Alert(
            watch_id=watch.watch_id,
            rule=rule.rule,
            raised_at=captured_at,
            departure_date=point.departure_date,
            stop_count=point.stop_count,
            cabin=point.cabin,
            price_cents=point.price_cents,
            currency=point.currency,
            all_time_low_cents=all_time_low_cents,
            recent_low_cents=recent.price_cents if recent else None,
            pct_below_recent=pct_recent,
            detail=detail,
        )
        raised.append(alert)

    return raised


def _low_before(
    store: Store,
    watch_id: str,
    cabin: str,
    stop_count: int,
    before_captured_at: str,
    excluded_prices: set | None = None,
) -> PricePoint | None:
    """The cheapest fare captured strictly before this poll's window.

    The comparison baseline is what the store knew BEFORE the poll under test:
    rows captured since `before_captured_at` belong to the poll itself and must
    not count as "prior", or a re-poll would read its own earlier capture as a
    new low. `excluded_prices` are the guard's placeholder prices, dropped so
    a legacy placeholder row is never the baseline a real fare is compared to.
    """
    sql = (
        "SELECT * FROM price_points WHERE watch_id = ? AND cabin = ? "
        "AND stop_count = ? AND captured_at < ? "
    )
    args: list = [watch_id, cabin, stop_count, before_captured_at]
    if excluded_prices:
        excluded = sorted(excluded_prices)
        sql += " AND price_cents NOT IN (%s)" % ",".join("?" * len(excluded))
        args += excluded
    sql += " ORDER BY price_cents ASC, captured_at ASC LIMIT 1"
    rows = store.conn.execute(sql, args).fetchall()
    from .prices import PricePoint as _PP

    return _PP.from_row(rows[0]) if rows else None


def _excluded_prices(store: Store, watch: Watch) -> set:
    """The placeholder prices in this watch's stored history, re-screened now.

    Re-applies the fare guard's own signature test to the rows already stored
    (Rule 4), so legacy placeholder rows captured before the guard existed are
    excluded from every low the alert engine quotes. An empty set - the normal
    case - means nothing is excluded and the reads are exactly as before.
    """
    from .fareguard import implausible_prices

    excluded = implausible_prices(
        store.points_for_watch(watch.watch_id),
        (watch.origin, watch.destination),
        watch.fare_guard,
    )
    return set(excluded)


# --- delivery ----------------------------------------------------------------


def _captain_hold_task_id(watch: Watch) -> str:
    if watch.delivery.captain_hold_task:
        return watch.delivery.captain_hold_task
    return f"flightwatch-alert-{watch.watch_id}"


def deliver_captain_hold(watch: Watch, alert: Alert, dry_run: bool = False) -> str:
    """Raise/refresh the durable captain-held reminder through firstmate.

    Uses the same primitive the property-tax and ICA personal reminders use: an
    ordinary backlog task held for the captain through `bin/fm-captain-hold.sh
    hold`, which repeats at every review until the captain's word clears it.
    `hold` is idempotent per task id, so re-raising an open alert refreshes the
    reminder instead of creating a second one.

    A closed task id is refused by `hold` rather than reopened, so if the
    configured id has been closed (a previous alert the captain released, or a
    test that completed the row), the hold is retried under a dated id - a new
    lifecycle for the new alert, still the same durable reminder semantics.
    """
    task_id = _captain_hold_task_id(watch)
    reason = alert.headline()
    body = alert.body()
    if dry_run:
        return f"captain_hold(dry-run): {task_id} :: {reason}"

    if not os.path.isfile(CAPTAIN_HOLD_BIN):
        raise AlertError(f"captain-hold binary not found: {CAPTAIN_HOLD_BIN}")

    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", prefix="fw-alert-", suffix=".txt", delete=False
    ) as fh:
        fh.write(reason + "\n\n" + body)
        reason_file = fh.name
    try:
        candidates = [task_id]
        if task_id == _captain_hold_task_id(watch):
            # A dated sibling keeps the reminder deliverable if the base id
            # has already been closed once.
            candidates.append(f"{task_id}-{now_iso()[:10].replace('-', '')}")
        proc = None
        last: subprocess.CompletedProcess | None = None
        for candidate in candidates:
            try:
                proc = subprocess.run(
                    [
                        "bash",
                        CAPTAIN_HOLD_BIN,
                        "hold",
                        candidate,
                        "--reason",
                        f"Fare alert for {watch.watch_id}: {reason}",
                        "--title",
                        f"Fare alert: {watch.watch_id}",
                        "--origin",
                        "flightwatch",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=CAPTAIN_HOLD_TIMEOUT,
                    stdin=subprocess.DEVNULL,
                )
            except subprocess.TimeoutExpired as exc:
                raise AlertError(
                    f"captain-hold hold timed out after {CAPTAIN_HOLD_TIMEOUT}s"
                ) from exc
            last = proc
            if proc.returncode == 0:
                task_id = candidate
                break
        proc = last
    finally:
        try:
            os.unlink(reason_file)
        except OSError:
            pass

    if proc is None or proc.returncode != 0:
        raise AlertError(
            f"captain-hold hold failed ({proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()[:400]}"
        )
    return f"captain_hold: {task_id} :: {reason}"


def deliver_summary_file(
    watch: Watch, alert: Alert, dry_run: bool = False
) -> str:
    """Append the alert to the persistent human-readable monitor log.

    The flightwatch monitor lane keeps this file current; the captain can read
    it directly. A relative path in the watch config resolves against the repo
    root, so the monitor writes to one stable location regardless of where the
    poll is run from.
    """
    raw = watch.delivery.summary_file
    if not raw:
        raise AlertError("delivery.summary_file is empty")
    path = Path(raw)
    if not path.is_absolute():
        path = _REPO_ROOT / raw
    if dry_run:
        return f"summary_file(dry-run): {path}"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"## {alert.raised_at} - {alert.headline()}\n\n")
            fh.write(alert.body() + "\n\n")
    except OSError as exc:
        raise AlertError(f"cannot append alert to {path}: {exc}") from exc
    return f"summary_file: {path}"


def deliver(watch: Watch, alert: Alert, dry_run: bool = False) -> tuple[str, ...]:
    """Deliver one alert through every channel the watch declares."""
    channels: list[str] = []
    errors: list[str] = []
    if watch.delivery.captain_hold:
        try:
            channels.append(deliver_captain_hold(watch, alert, dry_run=dry_run))
        except AlertError as exc:
            errors.append(str(exc))
    if watch.delivery.summary_file:
        try:
            channels.append(deliver_summary_file(watch, alert, dry_run=dry_run))
        except AlertError as exc:
            errors.append(str(exc))
    if errors:
        raise AlertError("; ".join(errors))
    return tuple(channels)


# --- the alert record in the store -------------------------------------------


def record_and_deliver(
    watch: Watch,
    store: Store,
    alerts: list[Alert],
    dry_run: bool = False,
) -> list[tuple[Alert, tuple[str, ...]]]:
    """Durably record each alert, then deliver it.

    The store row is written first and committed, so an alert survives a
    delivery failure and is retried on the next poll rather than vanishing.
    """
    out: list[tuple[Alert, tuple[str, ...]]] = []
    for alert in alerts:
        cur = store.conn.execute(
            "INSERT INTO alerts (watch_id, raised_at, rule, departure_date,"
            " stop_count, cabin, price_cents, currency, all_time_low_cents,"
            " recent_low_cents, pct_below_recent, detail) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                alert.watch_id,
                alert.raised_at,
                alert.rule,
                alert.departure_date,
                alert.stop_count,
                alert.cabin,
                alert.price_cents,
                alert.currency,
                alert.all_time_low_cents,
                alert.recent_low_cents,
                alert.pct_below_recent,
                alert.detail,
            ),
        )
        store.conn.commit()
        try:
            channels = deliver(watch, alert, dry_run=dry_run)
        except AlertError:
            channels = ()
        store.conn.execute(
            "UPDATE alerts SET delivery = ? WHERE id = ?",
            (json.dumps(list(channels)), int(cur.lastrowid or 0)),
        )
        store.conn.commit()
        out.append((alert, channels))
    return out


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def captain_hold_available() -> bool:
    """Whether the captain-hold primitive is reachable from this environment."""
    return os.path.isfile(CAPTAIN_HOLD_BIN) and bool(shutil.which("bash"))