"""Offline tests for flightwatch: no live network.

Run with:  python3 -m tests.test_flightwatch   (or  python3 tests/test_flightwatch.py)

Covers the watch model, the store's append-only invariants and its schema, the
alert engine (both trigger rules, repeat-suppression, min-stay floor), and the
fetch parser against a recorded Google payload. Every fetch in here goes
through a stubbed transport, so CI never touches the wire.

The live smoke test lives in README.md as a by-hand command; it is deliberately
NOT here, so a green loop does not depend on Google.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flightwatch import watch as W
from flightwatch.fetch import (
    _extract_chunk,
    _itineraries,
    _itinerary_carrier,
    _itinerary_stop_count,
    _parse_js_array,
    _price_grid,
)
from flightwatch.alerts import evaluate, _pct_below
from flightwatch.prices import PricePoint
from flightwatch.store import Store, check_schema, implausible_prices_in_store
from flightwatch.fareguard import (
    FareGuard,
    implausible_prices,
    min_duration_minutes,
    screen,
)

HERE = os.path.dirname(os.path.abspath(__file__))
_FIXTURES = os.path.join(HERE, "fixtures")

ROUTE = ("FRA", "SFO")
GUARD = FareGuard()


def _pt(day, stops, carrier, units, dur, cap, cabin="economy", watch_id="w"):
    """One PricePoint the way stored rows look in production."""
    return PricePoint(
        watch_id=watch_id, departure_date=day, stop_count=stops, cabin=cabin,
        price_cents=units * 100, currency="EUR", captured_at=cap,
        carrier=carrier, total_duration_minutes=dur,
    )


# --- fare guard (the placeholder-fare filter) ------------------------------


class FareGuardTests(unittest.TestCase):
    """Rules 1-3: refuse the placeholder run, never refuse a real fare."""

    REAL_CAP = "2026-11-28T23:26:00+00:00"

    def test_flat_run_with_impossible_duration_is_refused(self):
        # The observed placeholder: 15 far-out days, one byte-identical EUR 360,
        # durations alternating between impossible (196) and long (960/965).
        seq = [
            ("2027-01-14", 196), ("2027-01-15", 965), ("2027-01-19", 196),
            ("2027-01-20", 960), ("2027-01-21", 196), ("2027-01-22", 965),
            ("2027-01-23", 965), ("2027-01-24", 196), ("2027-01-25", 960),
            ("2027-01-26", 196), ("2027-01-27", 960), ("2027-01-28", 196),
            ("2027-01-29", 965), ("2027-01-30", 965), ("2027-01-31", 196),
        ]
        points = [_pt(day, 1, "TP", 360, dur, self.REAL_CAP) for day, dur in seq]
        verdict = screen(points, ROUTE, GUARD)
        self.assertEqual(verdict.rejected_count, 15)
        self.assertEqual({r.price_cents for r in verdict.rejected}, {36000})
        self.assertEqual(verdict.accepted, ())
        # The reason names the byte-identical run and a corroborating tell.
        detail = verdict.rejected[0].detail
        self.assertIn("byte-identical 360.00", detail)
        self.assertTrue("inconsistent durations" in detail or "below the" in detail)
        # Sibling band: the EUR 367 on the same far-out family joins the refusal.
        points.append(_pt("2027-02-12", 1, "TP", 367, 196, self.REAL_CAP))
        verdict2 = screen(points, ROUTE, GUARD)
        self.assertIn(36700, {r.price_cents for r in verdict2.rejected})

    def test_flat_run_without_a_tell_is_kept(self):
        # A genuine far-out flat block: 15 days at byte-identical EUR 1648,
        # consistent plausible non-stop durations, no duration tell.
        days = [
            "2027-01-14", "2027-01-15", "2027-01-16", "2027-01-17",
            "2027-01-18", "2027-01-19", "2027-01-20", "2027-01-21",
            "2027-01-22", "2027-01-23", "2027-01-24", "2027-01-25",
            "2027-01-26", "2027-01-27", "2027-01-28",
        ]
        points = [_pt(day, 0, "UA", 1648, 695, self.REAL_CAP) for day in days]
        verdict = screen(points, ROUTE, GUARD)
        self.assertEqual(verdict.rejected_count, 0)
        self.assertEqual(len(verdict.accepted), 15)

    def test_long_connection_cheap_fare_is_kept(self):
        # The defect of the previous guard attempt, exactly: the real
        # captain-verified near-term fares must survive. The TAP fare carries
        # a long Lisbon layover, and the parser reads its duration as 196 min
        # - far below the route floor. Rule 3 says a duration or connection
        # length can NEVER refuse a fare on its own, so all of these stay.
        floor = min_duration_minutes(ROUTE, 1)
        points = [
            _pt("2026-12-06", 1, "TP", 493, 196, self.REAL_CAP),
            _pt("2026-12-07", 1, "TP", 493, 960, self.REAL_CAP),
            _pt("2026-12-10", 1, "TP", 493, 196, self.REAL_CAP),
            _pt("2026-12-11", 1, "TP", 493, 196, self.REAL_CAP),
            _pt("2026-12-12", 1, "TP", 493, 965, self.REAL_CAP),
            _pt("2026-12-13", 1, "TP", 493, 196, self.REAL_CAP),
            _pt("2026-12-01", 1, "TP", 877, 196, self.REAL_CAP),
            _pt("2026-12-02", 1, "TK", 970, 191, self.REAL_CAP),
        ]
        # Several of these read a duration far below the route floor - the
        # evidence the old guard used as a drop rule. Under Rule 3 it means
        # nothing on its own, so every fare survives.
        self.assertTrue(all(p.total_duration_minutes < floor for p in points if p.total_duration_minutes < 900))
        self.assertTrue(any(p.total_duration_minutes >= floor for p in points))
        verdict = screen(points, ROUTE, GUARD)
        self.assertEqual(verdict.rejected_count, 0)
        self.assertEqual(len(verdict.accepted), 8)
        self.assertEqual({p.price_cents for p in verdict.accepted}, {49300, 87700, 97000})

    def test_far_out_flat_run_of_real_fares_is_kept(self):
        # Even a far-out byte-identical run (5+ days) with plausible, consistent
        # durations is kept: corroboration decides, not the run alone.
        days = ["2027-03-%02d" % i for i in range(1, 7)]
        points = [_pt(day, 1, "TK", 970, 1010, self.REAL_CAP) for day in days]
        verdict = screen(points, ROUTE, GUARD)
        self.assertEqual(verdict.rejected_count, 0)
        self.assertEqual(len(verdict.accepted), 6)

    def test_connection_length_alone_never_refuses(self):
        # A single fare with an absurd connection AND a short duration is kept:
        # Rule 3 forbids any standalone drop rule.
        points = [_pt("2027-01-14", 1, "XX", 50, 196, self.REAL_CAP)]
        verdict = screen(points, ROUTE, GUARD)
        self.assertEqual(verdict.rejected_count, 0)


# --- fare guard Rule 4: the quarantine-aware reads --------------------------


class QuarantineReadTests(unittest.TestCase):
    """Rule 4: legacy placeholder rows never set the all-time low."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "db.sqlite"))
        self.cap = "2026-11-28T23:26:00+00:00"

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_legacy_placeholder_rows_do_not_set_all_time_low(self):
        rows = [
            _pt(day, 1, "TP", 360, 196, self.cap)
            for day in (
                "2027-01-14", "2027-01-15", "2027-01-19", "2027-01-20",
                "2027-01-21", "2027-01-22", "2027-01-23", "2027-01-24",
                "2027-01-25", "2027-01-26", "2027-01-27", "2027-01-28",
                "2027-01-29", "2027-01-30", "2027-01-31",
            )
        ]
        rows.append(_pt("2027-02-12", 1, "TP", 367, 196, self.cap))
        rows.append(_pt("2026-12-06", 1, "TP", 493, 196, self.cap))
        rows.append(_pt("2027-01-18", 1, "AA", 433, 888, self.cap))
        self.store.append_points(rows)

        naive = self.store.all_time_low("w")
        self.assertEqual(naive.price_cents, 36000)

        excluded = implausible_prices_in_store(self.store, "w", ROUTE, FareGuard())
        self.assertIn(36000, excluded)
        self.assertIn(36700, excluded)
        low = self.store.all_time_low("w", exclude_prices=set(excluded))
        self.assertEqual(low.price_cents, 43300)
        self.assertEqual(low.departure_date, "2027-01-18")

        recent = self.store.recent_low("w", 400, exclude_prices=set(excluded))
        self.assertEqual(recent.price_cents, 43300)
        naive_recent = self.store.recent_low("w", 400)
        self.assertEqual(naive_recent.price_cents, 36000)

        # The quarantine table records a refusal with its rule and detail.
        verdict = screen(rows, ROUTE, FareGuard())
        self.assertTrue(verdict.rejected)
        self.store.record_quarantine(
            "w", "2027-01-01T00:00:00+00:00", verdict.rejected, "2027-01-01T00:00:00+00:00"
        )
        quar = self.store.quarantine("w")
        self.assertTrue(quar)
        self.assertIn(36000, {row["price_cents"] for row in quar})
        self.assertTrue(all(row["detail"] for row in quar))

    def test_implausible_prices_leaves_real_blocks_alone(self):
        # A genuine far-out flat United block (consistent 695-min non-stop) is
        # NOT flagged, even at one byte-identical price across many days.
        rows = [
            _pt(day, 0, "UA", 1369, 695, self.cap)
            for day in ("2027-01-29", "2027-01-30", "2027-01-31",
                        "2027-02-01", "2027-02-02")
        ]
        excluded = implausible_prices(rows, ROUTE, FareGuard())
        self.assertEqual(excluded, {})


# --- watch model ------------------------------------------------------------


class WatchModelTests(unittest.TestCase):
    def test_watch_1_parsing(self):
        watch = W.load_watch(os.path.join(os.path.dirname(HERE), "watches", "fra-sfo.yaml"))
        self.assertEqual(watch.watch_id, "fra-sfo-1")
        self.assertEqual(watch.origin, "FRA")
        self.assertEqual(watch.destination, "SFO")
        self.assertEqual(watch.trip, "oneway")
        self.assertEqual(watch.mode, "price_first")
        self.assertEqual(watch.cabins, ("economy",))
        self.assertEqual(watch.date_window.days, 90)
        self.assertEqual(watch.date_window.max_days, 180)
        self.assertEqual(watch.stop_policy.max_stops, 1)
        self.assertTrue(watch.stop_policy.prefer_nonstop)
        self.assertEqual(watch.min_stay_days, 7)
        self.assertEqual(watch.return_flexibility_days, (7, 14))
        self.assertEqual(watch.currency, "EUR")
        self.assertEqual(watch.alert.rule, "new_all_time_low")
        self.assertTrue(watch.delivery.captain_hold)
        self.assertTrue(watch.alert.repeat_until_cleared)

    def test_currency_defaults_from_origin(self):
        self.assertEqual(W.currency_for_origin("SIN"), "SGD")
        self.assertEqual(W.currency_for_origin("FRA"), "EUR")
        self.assertEqual(W.currency_for_origin("SFO"), "USD")

    def test_unknown_keys_rejected(self):
        with self.assertRaises(W.WatchError):
            W.parse_watch_text(
                "watch_id: x\norigin: AAA\ndestination: BBB\nstop_policy_typo: 1\n"
            )

    def test_forward_compatible_fields_accepted(self):
        text = (
            "watch_id: later\norigin: SIN\ndestination: LAX\n"
            "mode: availability_first\ntrip: roundtrip\ncabins: [business]\n"
            "airlines: [SQ]\ndepart_after: 2027-02-01\ndepart_before: 2027-02-08\n"
            "min_stay_days: 7\ncurrency: SGD\n"
        )
        watch = W.parse_watch_text(text)
        self.assertEqual(watch.mode, "availability_first")
        self.assertEqual(watch.airlines, ("SQ",))
        self.assertEqual(watch.currency, "SGD")

    def test_roundtrip_min_stay_required(self):
        text = (
            "watch_id: rt\norigin: FRA\ndestination: SFO\ntrip: roundtrip\n"
            "cabins: [economy]\nmin_stay_days: 7\n"
        )
        watch = W.parse_watch_text(text)
        self.assertEqual(watch.trip, "roundtrip")

    def test_window_slides_with_today(self):
        watch = W.Watch(
            watch_id="w", origin="AAA", destination="BBB",
            date_window=W.DateWindow(days=3),
        )
        today = _dt.date(2027, 5, 1)
        self.assertEqual(watch.date_window.departure_dates(today),
                         ["2027-05-01", "2027-05-02", "2027-05-03"])


# --- store -----------------------------------------------------------------


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "db.sqlite")
        self.store = Store(self.path)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _points(self, watch, day, stops, cabin, cents, ts="2027-01-01T00:00:00"):
        return [PricePoint(
            watch_id=watch, departure_date=day, stop_count=stops, cabin=cabin,
            price_cents=cents, currency="EUR", captured_at=ts,
        )]

    def test_append_and_all_time_low(self):
        self.store.append_points(self._points("w", "2027-06-01", 0, "economy", 90000, "2027-01-01T00:00:00"))
        self.store.append_points(self._points("w", "2027-06-02", 0, "economy", 80000, "2027-01-02T00:00:00"))
        low = self.store.all_time_low("w")
        self.assertEqual(low.price_cents, 80000)

    def test_recent_low_window(self):
        now = _dt.datetime.now(_dt.UTC)
        three_days_ago = (now - _dt.timedelta(days=3)).replace(microsecond=0).isoformat()
        today = now.replace(microsecond=0).isoformat()
        self.store.append_points(
            self._points("w", "2027-06-01", 0, "economy", 50000, three_days_ago))
        recent = self.store.recent_low("w", 2)  # nothing captured within 2 days
        self.assertIsNone(recent)
        self.store.append_points(
            self._points("w", "2027-06-01", 0, "economy", 40000, today))
        recent = self.store.recent_low("w", 30)
        self.assertIsNotNone(recent)
        self.assertEqual(recent.price_cents, 40000)

    def test_append_only_history(self):
        self.store.append_points(self._points("w", "2027-06-01", 0, "economy", 90000, "2027-06-01T00:00:00"))
        self.store.append_points(self._points("w", "2027-06-01", 0, "economy", 60000, "2027-06-05T00:00:00"))
        # Two rows for the same key: the history is preserved, not overwritten.
        points = self.store.points_for_watch("w")
        self.assertEqual(len(points), 2)
        self.assertEqual({p.price_cents for p in points}, {90000, 60000})
        # latest_point still resolves to the newest capture
        self.assertEqual(self.store.latest_point("w", "2027-06-01", 0, "economy").price_cents, 60000)

    def test_schema_check_reports_problems(self):
        problems = check_schema(self.path)
        self.assertEqual(problems, [])

    def test_newer_schema_refused(self):
        self.store.conn.execute("UPDATE meta SET value='99' WHERE key='schema_version'")
        self.store.conn.commit()
        with self.assertRaises(Exception):
            Store(self.path)


# --- alert engine ----------------------------------------------------------


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "db.sqlite"))
        self.watch = W.Watch(
            watch_id="w", origin="FRA", destination="SFO",
            cabins=("economy",),
            min_stay_days=7,
            alert=W.AlertRule(rule="new_all_time_low", repeat_until_cleared=True),
            delivery=W.Delivery(summary_file=os.path.join(self.tmp.name, "s.md")),
        )

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _p(self, day, stops, cabin, cents, ts):
        return PricePoint(
            watch_id="w", departure_date=day, stop_count=stops, cabin=cabin,
            price_cents=cents, currency="EUR", captured_at=ts,
        )

    def test_first_capture_records_one_baseline(self):
        # The real poll order: points are appended to the store BEFORE the
        # alert rule is evaluated, so the very first poll records exactly one
        # watch-level baseline alert, not one per (day, stops, cabin) key.
        today = _dt.date.today().isoformat()
        points = [
            self._p(today, 0, "economy", 90000, "2027-06-01T00:00:00"),
            self._p(today, 1, "economy", 80000, "2027-06-01T00:00:00"),
        ]
        self.store.append_points(points)
        alerts = evaluate(self.watch, self.store, points, "2027-06-01T00:00:00")
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].rule, "new_all_time_low")
        self.assertEqual(alerts[0].price_cents, 80000)
        self.assertIn("baseline", alerts[0].detail)

    def test_no_raise_when_not_low(self):
        today = _dt.date.today().isoformat()
        self.store.append_points([self._p(today, 0, "economy", 50000, "2027-05-30T00:00:00")])
        points = [self._p(today, 0, "economy", 80000, "2027-06-01T00:00:00")]
        self.store.append_points(points)
        alerts = evaluate(self.watch, self.store, points, "2027-06-01T00:00:00")
        self.assertEqual(alerts, [])

    def test_raise_when_new_low(self):
        today = _dt.date.today().isoformat()
        self.store.append_points([self._p(today, 0, "economy", 80000, "2027-05-30T00:00:00")])
        points = [self._p(today, 0, "economy", 70000, "2027-06-01T00:00:00")]
        self.store.append_points(points)
        alerts = evaluate(self.watch, self.store, points, "2027-06-01T00:00:00")
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].all_time_low_cents, 80000)

    def test_repoll_same_fare_does_not_refire(self):
        # A re-poll at the same price is not a new low: "prior" means rows
        # captured before this poll, and the same fare already captured is
        # not beaten by itself.
        today = _dt.date.today().isoformat()
        self.store.append_points([self._p(today, 0, "economy", 80000, "2027-05-30T00:00:00")])
        points = [self._p(today, 0, "economy", 80000, "2027-06-01T00:00:00")]
        self.store.append_points(points)
        alerts = evaluate(self.watch, self.store, points, "2027-06-01T00:00:00")
        self.assertEqual(alerts, [])

    def test_drop_below_recent_low(self):
        watch = W.Watch(
            watch_id="w", origin="FRA", destination="SFO", cabins=("economy",),
            alert=W.AlertRule(rule="drop_below_recent_low",
                              recent_drop_percent=10, recent_window_days=30),
            delivery=W.Delivery(summary_file=os.path.join(self.tmp.name, "s.md")),
        )
        today = _dt.date.today().isoformat()
        self.store.append_points([self._p(today, 0, "economy", 100000, today + "T00:00:00")])
        alerts = evaluate(watch, self.store,
                          [self._p(today, 0, "economy", 85000, "2027-06-01T00:00:00")],
                          "2027-06-01T00:00:00")
        self.assertEqual(len(alerts), 1)
        self.assertAlmostEqual(alerts[0].pct_below_recent, 15.0, places=2)

    def test_pct_below(self):
        self.assertEqual(_pct_below(80000, 100000), 20.0)
        self.assertEqual(_pct_below(100000, 100000), 0.0)
        self.assertEqual(_pct_below(0, 0), 100.0)

    def test_repeat_suppression_on_open_alert(self):
        from flightwatch.alerts import record_and_deliver
        today = _dt.date.today().isoformat()
        # First poll: the baseline alert is raised and recorded open.
        first_points = [self._p(today, 0, "economy", 90000, "2027-06-01T00:00:00")]
        self.store.append_points(first_points)
        first = evaluate(self.watch, self.store, first_points, "2027-06-01T00:00:00")
        record_and_deliver(self.watch, self.store, first, dry_run=True)
        # Second poll on the SAME key with a NEW low: the open alert already
        # covers it, so no duplicate record is minted - the reminder repeats
        # through the open captain-hold instead.
        again_points = [self._p(today, 0, "economy", 70000, "2027-06-02T00:00:00")]
        self.store.append_points(again_points)
        again = evaluate(self.watch, self.store, again_points, "2027-06-02T00:00:00")
        self.assertEqual(again, [])


# --- fetch parser (recorded payloads, no network) -------------------------


class FetchParseTests(unittest.TestCase):
    def _parse(self, filename):
        with open(os.path.join(_FIXTURES, filename), encoding="utf-8", errors="replace") as fh:
            html = fh.read()
        payload = _parse_js_array(_extract_chunk(html, "ds:1"))
        return _itineraries(payload)

    def test_price_extraction(self):
        pairs = self._parse("one-way-2026-12-05.html")
        self.assertTrue(pairs)
        prices = [price for _, price in pairs]
        self.assertGreater(min(prices), 0)

    def test_stops_and_carrier(self):
        pairs = self._parse("one-way-2026-12-05.html")
        found_nonstop = False
        for itin, price in pairs:
            stops = _itinerary_stop_count(itin)
            self.assertGreaterEqual(stops, 0)
            self.assertTrue(_itinerary_carrier(itin).isalpha())
            if stops == 0:
                found_nonstop = True
        self.assertTrue(found_nonstop, "a recorded payload should have a non-stop fare")

    def test_retry_on_transient_fetch_error(self):
        # The unofficial endpoint occasionally answers without the expected
        # payload; the fetch layer retries each day before counting it dead.
        # NOTE: `from flightwatch.fetch import fetch` above imports the
        # function; the module must be reached via importlib to avoid the
        # package attribute of the same name.
        import importlib
        import unittest.mock as mock

        fetch_mod = importlib.import_module("flightwatch.fetch")
        # The retry backoff is a real sleep; stub it so the test is instant.
        patcher = mock.patch.object(fetch_mod, "_sleep_between_retries")
        patcher.start()
        self.addCleanup(patcher.stop)

        class Flaky:
            def __init__(self):
                self.calls = 0

            def __call__(self, url, timeout):
                self.calls += 1
                if self.calls == 1:
                    return "<html>nope</html>"
                with open(os.path.join(_FIXTURES, "one-way-2026-12-05.html"),
                          encoding="utf-8", errors="replace") as fh:
                    return fh.read()

        flaky = Flaky()
        watch = W.Watch(
            watch_id="w", origin="FRA", destination="SFO",
            date_window=W.DateWindow(days=1, max_days=1),
        )
        points, empty = fetch_mod.fetch(
            watch, transport=flaky, timeout=5, today=_dt.date(2026, 11, 28)
        )
        self.assertEqual(flaky.calls, 2, "the bad answer is retried once")
        self.assertEqual(empty, [], "a retried day is not recorded as empty")
        self.assertTrue(points)

    def test_no_fares_grid(self):
        # A "today" day has no departures; Google answers with a per-day grid.
        with open(os.path.join(_FIXTURES, "no-fares-today.html"), encoding="utf-8",
                  errors="replace") as fh:
            html = fh.read()
        payload = _parse_js_array(_extract_chunk(html, "ds:1"))
        self.assertEqual(_itineraries(payload), [])
        grid = _price_grid(payload)
        self.assertTrue(grid, "the no-fares day should still expose a price grid")


if __name__ == "__main__":
    unittest.main(verbosity=2)
