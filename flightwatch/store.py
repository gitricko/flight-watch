"""The store: append-only fare history in local SQLite.

Keyed by (watch_id, departure_date, stop_count, cabin, price_cents, captured_at).
Every poll appends a new row and never rewrites history, so "cheapest ever" and
"% below recent low" are plain queries over rows that never move.

Stdlib `sqlite3` only: no new runtime dependency, no network.
"""

from __future__ import annotations

import datetime as _dt
import sqlite3
from pathlib import Path
from typing import Iterable

from .fareguard import FareGuard, implausible_prices as _implausible_prices
from .prices import PricePoint

SCHEMA_VERSION = 2

# Rows shown in the monitor summary's "cheapest upcoming" table.
SUMMARY_TABLE_ROWS = 12

_SCHEMA = """
CREATE TABLE IF NOT EXISTS price_points (
    watch_id          TEXT    NOT NULL,
    departure_date    TEXT    NOT NULL,
    stop_count        INTEGER NOT NULL,
    cabin             TEXT    NOT NULL,
    price_cents       INTEGER NOT NULL,
    currency          TEXT    NOT NULL,
    captured_at       TEXT    NOT NULL,
    carrier           TEXT    NOT NULL DEFAULT '',
    return_date       TEXT    NOT NULL DEFAULT '',
    total_duration_minutes INTEGER NOT NULL DEFAULT 0,
    source            TEXT    NOT NULL DEFAULT '',
    transport         TEXT    NOT NULL DEFAULT '',
    itinerary_id      TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_price_watch_key
    ON price_points (watch_id, departure_date, stop_count, cabin);
CREATE INDEX IF NOT EXISTS ix_price_watch_captured
    ON price_points (watch_id, captured_at);
CREATE INDEX IF NOT EXISTS ix_price_cabin
    ON price_points (cabin);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS poll_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id      TEXT    NOT NULL,
    started_at    TEXT    NOT NULL,
    finished_at   TEXT    NOT NULL DEFAULT '',
    days_fetched  INTEGER NOT NULL DEFAULT 0,
    points        INTEGER NOT NULL DEFAULT 0,
    errors        TEXT    NOT NULL DEFAULT '',
    canary_ok     INTEGER NOT NULL DEFAULT 0,
    alerts        INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_poll_runs_watch ON poll_runs (watch_id, started_at);

CREATE TABLE IF NOT EXISTS alerts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id       TEXT    NOT NULL,
    raised_at      TEXT    NOT NULL,
    cleared_at     TEXT    NOT NULL DEFAULT '',
    rule           TEXT    NOT NULL,
    departure_date TEXT    NOT NULL,
    stop_count     INTEGER NOT NULL,
    cabin          TEXT    NOT NULL,
    price_cents    INTEGER NOT NULL,
    currency       TEXT    NOT NULL,
    all_time_low_cents INTEGER,
    recent_low_cents   INTEGER,
    pct_below_recent   REAL,
    detail         TEXT    NOT NULL DEFAULT '',
    delivery       TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_alerts_watch_open
    ON alerts (watch_id, cleared_at, raised_at);

-- The fare guard's quarantine: a candidate fare refused as a placeholder lands
-- here, with the rule that fired and why, instead of being silently dropped.
-- It is deliberately NOT a price_points row, so a quarantined fare can never
-- be read back as an all-time low, and the captain can audit what the guard
-- threw away. Schema v2 adds this table; a v1 store is opened and migrated by
-- the CREATE TABLE IF NOT EXISTS below.
CREATE TABLE IF NOT EXISTS quarantined_fares (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id       TEXT    NOT NULL,
    quarantined_at TEXT    NOT NULL,
    departure_date TEXT    NOT NULL,
    stop_count     INTEGER NOT NULL,
    cabin          TEXT    NOT NULL,
    price_cents    INTEGER NOT NULL,
    currency       TEXT    NOT NULL,
    carrier        TEXT    NOT NULL DEFAULT '',
    rule           TEXT    NOT NULL DEFAULT '',
    detail         TEXT    NOT NULL DEFAULT '',
    captured_at    TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_quarantine_watch
    ON quarantined_fares (watch_id, quarantined_at);
"""


class StoreError(RuntimeError):
    """The store could not be opened, written, or read."""


class Store:
    """Append-only price history for every watch, in one local SQLite file."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.conn = sqlite3.connect(str(self.path), timeout=30)
        except sqlite3.Error as exc:
            raise StoreError(f"cannot open store {self.path}: {exc}") from exc
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    def _init_schema(self) -> None:
        try:
            self.conn.executescript(_SCHEMA)
            version = self._get_meta("schema_version")
            if version is not None and int(version) > SCHEMA_VERSION:
                raise StoreError(
                    f"store {self.path} has schema_version {version}, newer than this "
                    f"build understands ({SCHEMA_VERSION})"
                )
            self._set_meta("schema_version", str(SCHEMA_VERSION))
            self.conn.commit()
        except sqlite3.Error as exc:
            raise StoreError(f"cannot initialise store {self.path}: {exc}") from exc

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # --- meta ----------------------------------------------------------------

    def _get_meta(self, key: str) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def _set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def count_points_before(self, watch_id: str, before_captured_at: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM price_points WHERE watch_id = ? AND captured_at < ?",
            (watch_id, before_captured_at),
        ).fetchone()
        return int(row[0]) if row else 0

    # --- writes --------------------------------------------------------------

    def append_points(self, points: Iterable[PricePoint]) -> int:
        """Append price points. Append-only: nothing is ever updated or deleted."""
        rows = [p.to_row() for p in points]
        if not rows:
            return 0
        try:
            self.conn.executemany(
                "INSERT INTO price_points ("
                "watch_id, departure_date, stop_count, cabin, price_cents, currency,"
                " captured_at, carrier, return_date, total_duration_minutes, source,"
                " transport, itinerary_id"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
            self.conn.commit()
        except sqlite3.Error as exc:
            raise StoreError(f"cannot append price points: {exc}") from exc
        return len(rows)

    def record_poll_run(
        self,
        watch_id: str,
        started_at: str,
        finished_at: str,
        days_fetched: int,
        points: int,
        errors: str = "",
        canary_ok: bool = False,
        alerts: int = 0,
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO poll_runs (watch_id, started_at, finished_at, days_fetched,"
            " points, errors, canary_ok, alerts) VALUES (?,?,?,?,?,?,?,?)",
            (
                watch_id,
                started_at,
                finished_at,
                days_fetched,
                points,
                errors,
                1 if canary_ok else 0,
                alerts,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    # --- writes: quarantine -------------------------------------------------

    def record_quarantine(
        self,
        watch_id: str,
        quarantined_at: str,
        rejections: Iterable,
        captured_at: str = "",
    ) -> int:
        """Record the fare guard's refusals for one poll.

        Quarantine rows are the guard's loud, auditable trail: a fare refused
        as a placeholder lands here with the rule and the reason, instead of
        vanishing. They are NOT price_points, so a quarantined fare can never
        be read back as an all-time low.
        """
        rows = [
            (
                watch_id,
                quarantined_at,
                rejection.departure_date,
                rejection.stop_count,
                rejection.cabin,
                rejection.price_cents,
                rejection.currency,
                getattr(rejection, "carrier", ""),
                rejection.rule,
                rejection.detail,
                captured_at,
            )
            for rejection in rejections
        ]
        if not rows:
            return 0
        try:
            self.conn.executemany(
                "INSERT INTO quarantined_fares (watch_id, quarantined_at,"
                " departure_date, stop_count, cabin, price_cents, currency,"
                " carrier, rule, detail, captured_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
            self.conn.commit()
        except sqlite3.Error as exc:
            raise StoreError(f"cannot record quarantine: {exc}") from exc
        return len(rows)

    def quarantine(self, watch_id: str, limit: int = 20) -> list[sqlite3.Row]:
        """The most recent quarantined fares for one watch, newest first."""
        return self.conn.execute(
            "SELECT * FROM quarantined_fares WHERE watch_id = ? "
            "ORDER BY id DESC LIMIT ?",
            (watch_id, limit),
        ).fetchall()

    # --- reads ---------------------------------------------------------------

    def points_for_watch(self, watch_id: str) -> list[PricePoint]:
        rows = self.conn.execute(
            "SELECT * FROM price_points WHERE watch_id = ? "
            "ORDER BY departure_date, stop_count, cabin, captured_at",
            (watch_id,),
        ).fetchall()
        return [PricePoint.from_row(r) for r in rows]

    def latest_point(
        self, watch_id: str, departure_date: str, stop_count: int, cabin: str
    ) -> PricePoint | None:
        row = self.conn.execute(
            "SELECT * FROM price_points "
            "WHERE watch_id = ? AND departure_date = ? AND stop_count = ? AND cabin = ? "
            "ORDER BY captured_at DESC LIMIT 1",
            (watch_id, departure_date, stop_count, cabin),
        ).fetchone()
        return PricePoint.from_row(row) if row else None

    def all_time_low(
        self,
        watch_id: str,
        cabin: str | None = None,
        stop_count: int | None = None,
        exclude_prices: Iterable[int] | None = None,
        origin: str = "",
        destination: str = "",
        guard: FareGuard | None = None,
    ) -> PricePoint | None:
        """The cheapest fare ever stored for this watch.

        `captured_at` only breaks exact ties, so the answer is stable and
        deterministic: the same cheapest fare keeps its first-seen capture time
        instead of a poll re-reading it as "newly captured".

        Quarantine-aware (the fare guard's Rule 4): legacy placeholder rows
        captured before the guard existed are still in the append-only history,
        so a caller can either name the excluded prices itself (`exclude_prices`)
        or pass the watch's `origin`/`destination` and let this query re-apply
        the guard's own signature test to the stored rows - which is what stops
        the old EUR 360 block from ever being quoted as the all-time low.
        """
        excluded: set[int] = {int(p) for p in (exclude_prices or ())}
        if not excluded and origin and destination:
            excluded = set(
                implausible_prices_in_store(
                    self, watch_id, (origin, destination), guard
                )
            )
        sql = "SELECT * FROM price_points WHERE watch_id = ?"
        args: list = [watch_id]
        if cabin is not None:
            sql += " AND cabin = ?"
            args.append(cabin)
        if stop_count is not None:
            sql += " AND stop_count = ?"
            args.append(stop_count)
        if excluded:
            sql += " AND price_cents NOT IN (%s)" % ",".join("?" * len(excluded))
            args += sorted(excluded)
        sql += " ORDER BY price_cents ASC, captured_at ASC LIMIT 1"
        row = self.conn.execute(sql, args).fetchone()
        return PricePoint.from_row(row) if row else None

    def recent_low(
        self,
        watch_id: str,
        window_days: int,
        cabin: str | None = None,
        exclude_prices: Iterable[int] | None = None,
    ) -> PricePoint | None:
        """The cheapest fare captured in the last `window_days` days.

        The window runs on `captured_at`, not departure date, so it means
        "what did we actually observe recently" - the denominator a "drop below
        the recent low" alert is measured against. `exclude_prices` (the fare
        guard's Rule 4) drops placeholder prices so the denominator is a real
        fare, not a legacy placeholder row.
        """
        sql = (
            "SELECT * FROM price_points "
            "WHERE watch_id = ? AND captured_at >= datetime('now', ?)"
            + (" AND cabin = ?" if cabin is not None else "")
        )
        args: list = [watch_id, f"-{int(window_days)} days"]
        if cabin is not None:
            args.append(cabin)
        if exclude_prices:
            excluded = sorted({int(p) for p in exclude_prices})
            sql += " AND price_cents NOT IN (%s)" % ",".join("?" * len(excluded))
            args += excluded
        sql += " ORDER BY price_cents ASC, captured_at ASC LIMIT 1"
        row = self.conn.execute(sql, args).fetchone()
        return PricePoint.from_row(row) if row else None

    def cheapest_upcoming(
        self,
        watch_id: str,
        cabin: str | None = None,
        max_stops: int | None = None,
        limit: int = SUMMARY_TABLE_ROWS,
        exclude_prices: Iterable[int] | None = None,
    ) -> list[PricePoint]:
        """The cheapest fares held for upcoming departure days (one per day).

        `exclude_prices` (the fare guard's Rule 4) drops placeholder prices so
        the table the captain reads is built over bookable fares only.
        """
        sql = (
            "SELECT p.* FROM price_points p "
            "JOIN (SELECT watch_id, departure_date, stop_count, cabin,"
            "           MAX(captured_at) AS captured_at "
            "      FROM price_points WHERE watch_id = ? GROUP BY 1,2,3,4) latest "
            "  ON p.watch_id = latest.watch_id "
            " AND p.departure_date = latest.departure_date "
            " AND p.stop_count = latest.stop_count AND p.cabin = latest.cabin "
            " AND p.captured_at = latest.captured_at "
            "WHERE p.departure_date >= date('now')"
        )
        args: list = [watch_id]
        if cabin is not None:
            sql += " AND p.cabin = ?"
            args.append(cabin)
        if max_stops is not None:
            sql += " AND p.stop_count <= ?"
            args.append(max_stops)
        if exclude_prices:
            excluded = sorted({int(p) for p in exclude_prices})
            sql += " AND p.price_cents NOT IN (%s)" % ",".join("?" * len(excluded))
            args += excluded
        # Ordered by fare, then by date, so the rows are genuinely the cheapest
        # upcoming fares; the low-priced flat stretches Google returns for far-
        # future dates cannot fill the table.
        sql += " ORDER BY p.price_cents ASC, p.departure_date ASC LIMIT ?"
        args.append(int(limit))
        rows = self.conn.execute(sql, args).fetchall()
        return [PricePoint.from_row(r) for r in rows]

    def open_alerts(self, watch_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM alerts WHERE watch_id = ? AND cleared_at = '' "
            "ORDER BY raised_at DESC",
            (watch_id,),
        ).fetchall()

    def all_alerts(self, watch_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM alerts WHERE watch_id = ? ORDER BY raised_at DESC",
            (watch_id,),
        ).fetchall()

    def clear_alerts(self, watch_id: str, cleared_at: str) -> int:
        cur = self.conn.execute(
            "UPDATE alerts SET cleared_at = ? WHERE watch_id = ? AND cleared_at = ''",
            (cleared_at, watch_id),
        )
        self.conn.commit()
        return int(cur.rowcount or 0)

    def poll_runs(self, watch_id: str, limit: int = 10) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM poll_runs WHERE watch_id = ? ORDER BY id DESC LIMIT ?",
            (watch_id, limit),
        ).fetchall()

    def counts(self, watch_id: str) -> dict[str, int]:
        def one(sql: str, args: tuple) -> int:
            row = self.conn.execute(sql, args).fetchone()
            return int(row[0]) if row else 0

        return {
            "points": one(
                "SELECT COUNT(*) FROM price_points WHERE watch_id = ?", (watch_id,)
            ),
            "distinct_days": one(
                "SELECT COUNT(DISTINCT departure_date) FROM price_points "
                "WHERE watch_id = ?",
                (watch_id,),
            ),
            "open_alerts": one(
                "SELECT COUNT(*) FROM alerts WHERE watch_id = ? AND cleared_at = ''",
                (watch_id,),
            ),
            "quarantined": one(
                "SELECT COUNT(*) FROM quarantined_fares WHERE watch_id = ?",
                (watch_id,),
            ),
        }


# --- quarantine-aware reads (fare guard Rule 4) ------------------------------


def implausible_prices_in_store(
    store: "Store",
    watch_id: str,
    route: tuple[str, str],
    guard: FareGuard | None = None,
) -> dict[int, str]:
    """The placeholder prices in this watch's STORED history, with reasons.

    The fare guard runs at the fetch/store boundary, so new placeholder rows
    are quarantined before they ever reach `price_points`. Rows captured before
    the guard existed are still there, though - the history is append-only and
    is never rewritten - so any read that quotes a "low" re-applies the guard's
    own signature test to the stored rows first. Returns {price_cents: reason};
    a price absent from the result is plausible.
    """
    return _implausible_prices(store.points_for_watch(watch_id), route, guard)


# --- schema check ------------------------------------------------------------


def check_schema(path: str | Path) -> list[str]:
    """Structural check of a store, used by the offline schema test.

    Verifies the required tables, the key columns the append-only history
    depends on, and that a real row round-trips through PricePoint. Returns a
    list of problems; empty means healthy.
    """
    problems: list[str] = []
    store = Store(path)
    try:
        tables = {
            r["name"]
            for r in store.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        for table in ("price_points", "meta", "poll_runs", "alerts", "quarantined_fares"):
            if table not in tables:
                problems.append(f"missing table: {table}")
        cols = {
            r["name"]
            for r in store.conn.execute("PRAGMA table_info(price_points)").fetchall()
        }
        required = {
            "watch_id",
            "departure_date",
            "stop_count",
            "cabin",
            "price_cents",
            "captured_at",
        }
        missing = required - cols
        if missing:
            problems.append(f"price_points missing columns: {sorted(missing)}")
        rows = store.conn.execute("SELECT * FROM price_points LIMIT 1").fetchall()
        for row in rows:
            point = PricePoint.from_row(row)
            if point.price_cents <= 0:
                problems.append("a stored row has a non-positive price_cents")
                break
            if not point.departure_date or not point.captured_at:
                problems.append("a stored row is missing a date or a timestamp")
                break
        return problems
    finally:
        store.close()


def _parse_iso(value: str) -> _dt.datetime | None:
    try:
        return _dt.datetime.fromisoformat(value)
    except ValueError:
        return None