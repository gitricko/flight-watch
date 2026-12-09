"""Test price history with multiple days."""

from __future__ import annotations

import datetime as _dt
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flightwatch.recrawl import (
    RecrawlSpec,
    Itinerary,
    RecrawlReport,
    _build_price_history,
    _write_price_history_md,
    _load_all_reports,
    _write_report_json,
)
from pathlib import Path


class PriceHistoryMultiDayTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.out_dir = Path(self.tmpdir)
        self.spec = RecrawlSpec(
            origins=["FRA"],
            destination="SFO",
            departure_date="2026-12-15",
            return_date="2026-12-22",
            cabin="business",
            currency="EUR",
            max_stops=1,
            max_layover_min=180,
            passengers=3,
            out_dir=str(self.out_dir),
        )

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_price_history_two_days_falling(self):
        """Test price history with two days showing falling prices."""
        # Day 1 report
        it1 = Itinerary(
            origin="FRA", destination="SFO", departure_date="2026-12-15",
            return_date="2026-12-22", cabin="business", stops=0,
            stop_city="DIRECT", marketing_flight_numbers="LH 456",
            airlines="Lufthansa", journey_time_minutes=695,
            layover_minutes=0, per_ticket_price_cents=150000,
            currency="EUR", booking_url="https://example.com"
        )
        report1 = RecrawlReport(
            spec=self.spec,
            run_date="2026-12-01",
            timestamp="2026-12-01T12:00:00+00:00",
            itineraries=[it1],
            no_fares_origins=[],
            errors=[],
        )
        _write_report_json(report1, self.out_dir)

        # Day 2 report - price dropped
        it2 = Itinerary(
            origin="FRA", destination="SFO", departure_date="2026-12-15",
            return_date="2026-12-22", cabin="business", stops=0,
            stop_city="DIRECT", marketing_flight_numbers="LH 456",
            airlines="Lufthansa", journey_time_minutes=695,
            layover_minutes=0, per_ticket_price_cents=140000,
            currency="EUR", booking_url="https://example.com"
        )
        report2 = RecrawlReport(
            spec=self.spec,
            run_date="2026-12-02",
            timestamp="2026-12-02T12:00:00+00:00",
            itineraries=[it2],
            no_fares_origins=[],
            errors=[],
        )
        _write_report_json(report2, self.out_dir)

        # Build history
        reports = _load_all_reports(self.out_dir)
        self.assertEqual(len(reports), 2)

        entries = _build_price_history(reports, self.spec)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry.prices["2026-12-01"], 150000)
        self.assertEqual(entry.prices["2026-12-02"], 140000)
        self.assertEqual(entry.verdict(), "falling")

        # Write price history
        history_path = _write_price_history_md(entries, self.out_dir, self.spec)
        content = history_path.read_text()
        self.assertIn("falling", content)
        self.assertIn("1500.00 EUR", content)  # day 1
        self.assertIn("1400.00 EUR", content)  # day 2
        self.assertIn("-6.7%", content)  # cumulative delta

    def test_price_history_three_days_volatile(self):
        """Test price history with volatile prices."""
        prices = {
            "2026-12-01": 150000,
            "2026-12-02": 120000,
            "2026-12-03": 180000,
        }
        for date_str, price in prices.items():
            it = Itinerary(
                origin="FRA", destination="SFO", departure_date="2026-12-15",
                return_date="2026-12-22", cabin="business", stops=0,
                stop_city="DIRECT", marketing_flight_numbers="LH 456",
                airlines="Lufthansa", journey_time_minutes=695,
                layover_minutes=0, per_ticket_price_cents=price,
                currency="EUR", booking_url="https://example.com"
            )
            report = RecrawlReport(
                spec=self.spec,
                run_date=date_str,
                timestamp=f"{date_str}T12:00:00+00:00",
                itineraries=[it],
                no_fares_origins=[],
                errors=[],
            )
            _write_report_json(report, self.out_dir)

        reports = _load_all_reports(self.out_dir)
        self.assertEqual(len(reports), 3)

        entries = _build_price_history(reports, self.spec)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].verdict(), "volatile")

    def test_price_history_multiple_origins(self):
        """Test price history with multiple origins."""
        # Day 1: two origins
        it1a = Itinerary(
            origin="FRA", destination="SFO", departure_date="2026-12-15",
            return_date="2026-12-22", cabin="business", stops=0,
            stop_city="DIRECT", marketing_flight_numbers="LH 456",
            airlines="Lufthansa", journey_time_minutes=695,
            layover_minutes=0, per_ticket_price_cents=150000,
            currency="EUR", booking_url="https://example.com"
        )
        it1b = Itinerary(
            origin="MUC", destination="SFO", departure_date="2026-12-15",
            return_date="2026-12-22", cabin="business", stops=0,
            stop_city="DIRECT", marketing_flight_numbers="LH 321",
            airlines="Lufthansa", journey_time_minutes=720,
            layover_minutes=0, per_ticket_price_cents=160000,
            currency="EUR", booking_url="https://example.com"
        )
        report1 = RecrawlReport(
            spec=self.spec,
            run_date="2026-12-01",
            timestamp="2026-12-01T12:00:00+00:00",
            itineraries=[it1a, it1b],
            no_fares_origins=[],
            errors=[],
        )
        _write_report_json(report1, self.out_dir)

        # Day 2: FRA price drops, MUC price rises
        it2a = Itinerary(
            origin="FRA", destination="SFO", departure_date="2026-12-15",
            return_date="2026-12-22", cabin="business", stops=0,
            stop_city="DIRECT", marketing_flight_numbers="LH 456",
            airlines="Lufthansa", journey_time_minutes=695,
            layover_minutes=0, per_ticket_price_cents=140000,
            currency="EUR", booking_url="https://example.com"
        )
        it2b = Itinerary(
            origin="MUC", destination="SFO", departure_date="2026-12-15",
            return_date="2026-12-22", cabin="business", stops=0,
            stop_city="DIRECT", marketing_flight_numbers="LH 321",
            airlines="Lufthansa", journey_time_minutes=720,
            layover_minutes=0, per_ticket_price_cents=170000,
            currency="EUR", booking_url="https://example.com"
        )
        report2 = RecrawlReport(
            spec=self.spec,
            run_date="2026-12-02",
            timestamp="2026-12-02T12:00:00+00:00",
            itineraries=[it2a, it2b],
            no_fares_origins=[],
            errors=[],
        )
        _write_report_json(report2, self.out_dir)

        reports = _load_all_reports(self.out_dir)
        entries = _build_price_history(reports, self.spec)
        self.assertEqual(len(entries), 2)

        # Check FRA entry (falling)
        fra_entry = next(e for e in entries if e.key[0] == "FRA")
        self.assertEqual(fra_entry.prices["2026-12-01"], 150000)
        self.assertEqual(fra_entry.prices["2026-12-02"], 140000)
        self.assertEqual(fra_entry.verdict(), "falling")

        # Check MUC entry (rising)
        muc_entry = next(e for e in entries if e.key[0] == "MUC")
        self.assertEqual(muc_entry.prices["2026-12-01"], 160000)
        self.assertEqual(muc_entry.prices["2026-12-02"], 170000)
        self.assertEqual(muc_entry.verdict(), "rising")

    def test_price_history_missing_day(self):
        """Test price history handles missing days correctly."""
        # Day 1
        it1 = Itinerary(
            origin="FRA", destination="SFO", departure_date="2026-12-15",
            return_date="2026-12-22", cabin="business", stops=0,
            stop_city="DIRECT", marketing_flight_numbers="LH 456",
            airlines="Lufthansa", journey_time_minutes=695,
            layover_minutes=0, per_ticket_price_cents=150000,
            currency="EUR", booking_url="https://example.com"
        )
        report1 = RecrawlReport(
            spec=self.spec,
            run_date="2026-12-01",
            timestamp="2026-12-01T12:00:00+00:00",
            itineraries=[it1],
            no_fares_origins=[],
            errors=[],
        )
        _write_report_json(report1, self.out_dir)

        # Day 3 (skip day 2)
        it3 = Itinerary(
            origin="FRA", destination="SFO", departure_date="2026-12-15",
            return_date="2026-12-22", cabin="business", stops=0,
            stop_city="DIRECT", marketing_flight_numbers="LH 456",
            airlines="Lufthansa", journey_time_minutes=695,
            layover_minutes=0, per_ticket_price_cents=140000,
            currency="EUR", booking_url="https://example.com"
        )
        report3 = RecrawlReport(
            spec=self.spec,
            run_date="2026-12-03",
            timestamp="2026-12-03T12:00:00+00:00",
            itineraries=[it3],
            no_fares_origins=[],
            errors=[],
        )
        _write_report_json(report3, self.out_dir)

        reports = _load_all_reports(self.out_dir)
        entries = _build_price_history(reports, self.spec)
        entry = entries[0]

        # Should have prices for day 1 and day 3, but not day 2
        self.assertIn("2026-12-01", entry.prices)
        self.assertIn("2026-12-03", entry.prices)
        self.assertNotIn("2026-12-02", entry.prices)

        history_path = _write_price_history_md(entries, self.out_dir, self.spec)
        content = history_path.read_text()
        # Day 2 should show as "—" (missing)
        self.assertIn("—", content)


if __name__ == "__main__":
    unittest.main(verbosity=2)