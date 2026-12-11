"""Offline tests for the recrawl command."""

from __future__ import annotations

import datetime as _dt
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flightwatch.recrawl import (
    RecrawlSpec,
    Itinerary,
    RecrawlReport,
    _build_watch_for_origin,
    _extract_itineraries,
    _build_price_history,
    _write_price_history_md,
    _load_all_reports,
    _write_report_json,
)
from flightwatch.prices import PricePoint
from flightwatch.fetch import fetch_day
import flightwatch.fetch as fetch_mod


HERE = os.path.dirname(os.path.abspath(__file__))
_FIXTURES = os.path.join(HERE, "fixtures")


class RecrawlSpecTests(unittest.TestCase):
    def test_load_valid_spec(self):
        spec_path = os.path.join(_FIXTURES, "recrawl-spec-example.json")
        spec = RecrawlSpec.from_json(spec_path)
        self.assertEqual(spec.origins, ["FRA", "MUC"])
        self.assertEqual(spec.destination, "SFO")
        self.assertEqual(spec.departure_date, "2026-12-15")
        self.assertEqual(spec.return_date, "2026-12-22")
        self.assertEqual(spec.cabin, "business")
        self.assertEqual(spec.currency, "EUR")
        self.assertEqual(spec.max_stops, 1)
        self.assertEqual(spec.max_layover_min, 180)
        self.assertEqual(spec.passengers, 3)

    def test_validate_spec(self):
        spec = RecrawlSpec(
            origins=["FRA"],
            destination="SFO",
            departure_date="2026-12-15",
            return_date="2026-12-22",
            cabin="business",
            currency="EUR",
            max_stops=1,
            max_layover_min=180,
            passengers=3,
            out_dir="/tmp/test",
        )
        spec.validate()  # should not raise

    def test_invalid_origins(self):
        spec = RecrawlSpec(
            origins=["FR"],  # not 3 letters
            destination="SFO",
            departure_date="2026-12-15",
            return_date="2026-12-22",
            cabin="business",
            currency="EUR",
            max_stops=1,
            max_layover_min=180,
            passengers=3,
            out_dir="/tmp/test",
        )
        with self.assertRaises(ValueError):
            spec.validate()


class WatchConstructionTests(unittest.TestCase):
    def test_build_watch_for_origin(self):
        spec = RecrawlSpec(
            origins=["FRA"],
            destination="SFO",
            departure_date="2026-12-15",
            return_date="2026-12-22",
            cabin="business",
            currency="EUR",
            max_stops=1,
            max_layover_min=180,
            passengers=3,
            out_dir="/tmp/test",
        )
        watch = _build_watch_for_origin(spec, "FRA")
        self.assertEqual(watch.origin, "FRA")
        self.assertEqual(watch.destination, "SFO")
        self.assertEqual(watch.trip, "roundtrip")
        self.assertEqual(watch.mode, "availability_first")
        self.assertEqual(watch.cabins, ("business",))
        self.assertEqual(watch.min_stay_days, 7)  # 22-15 = 7 days
        self.assertEqual(watch.date_window.days, 1)
        self.assertEqual(watch.date_window.max_days, 1)
        self.assertEqual(watch.stop_policy.max_stops, 1)
        self.assertEqual(watch.currency, "EUR")
        self.assertEqual(watch.passengers, 3)


class ItineraryTests(unittest.TestCase):
    def test_itinerary_key(self):
        it = Itinerary(
            origin="FRA",
            destination="SFO",
            departure_date="2026-12-15",
            return_date="2026-12-22",
            cabin="business",
            stops=0,
            stop_city="DIRECT",
            marketing_flight_numbers="LH 456",
            airlines="Lufthansa",
            journey_time_minutes=695,
            layover_minutes=0,
            per_ticket_price_cents=150000,
            currency="EUR",
            booking_url="https://example.com",
        )
        key = it.key()
        self.assertEqual(key, ("FRA", "DIRECT", "LH 456"))

    def test_itinerary_key_one_stop(self):
        it = Itinerary(
            origin="FRA",
            destination="SFO",
            departure_date="2026-12-15",
            return_date="2026-12-22",
            cabin="business",
            stops=1,
            stop_city="LIS",
            marketing_flight_numbers="TP 123 / TP 456",
            airlines="TAP Air Portugal",
            journey_time_minutes=960,
            layover_minutes=180,
            per_ticket_price_cents=120000,
            currency="EUR",
            booking_url="https://example.com",
        )
        key = it.key()
        self.assertEqual(key, ("FRA", "LIS", "TP 123 / TP 456"))

    def test_pax_scaled_total(self):
        it = Itinerary(
            origin="FRA",
            destination="SFO",
            departure_date="2026-12-15",
            return_date="2026-12-22",
            cabin="business",
            stops=0,
            stop_city="DIRECT",
            marketing_flight_numbers="LH 456",
            airlines="Lufthansa",
            journey_time_minutes=695,
            layover_minutes=0,
            per_ticket_price_cents=150000,
            currency="EUR",
            booking_url="https://example.com",
        )
        self.assertEqual(it.pax_scaled_total_cents(3), 450000)

    def test_journey_time_str(self):
        it = Itinerary(
            origin="FRA",
            destination="SFO",
            departure_date="2026-12-15",
            return_date="2026-12-22",
            cabin="business",
            stops=0,
            stop_city="DIRECT",
            marketing_flight_numbers="LH 456",
            airlines="Lufthansa",
            journey_time_minutes=695,  # 11h 35m
            layover_minutes=0,
            per_ticket_price_cents=150000,
            currency="EUR",
            booking_url="https://example.com",
        )
        self.assertEqual(it.journey_time_str(), "11h 35m")

    def test_layover_str(self):
        it_direct = Itinerary(
            origin="FRA", destination="SFO", departure_date="2026-12-15",
            return_date="2026-12-22", cabin="business", stops=0,
            stop_city="DIRECT", marketing_flight_numbers="LH 456",
            airlines="Lufthansa", journey_time_minutes=695,
            layover_minutes=0, per_ticket_price_cents=150000,
            currency="EUR", booking_url="https://example.com"
        )
        self.assertEqual(it_direct.layover_str(), "DIRECT")

        it_stop = Itinerary(
            origin="FRA", destination="SFO", departure_date="2026-12-15",
            return_date="2026-12-22", cabin="business", stops=1,
            stop_city="LIS", marketing_flight_numbers="TP 123 / TP 456",
            airlines="TAP Air Portugal", journey_time_minutes=960,
            layover_minutes=180, per_ticket_price_cents=120000,
            currency="EUR", booking_url="https://example.com"
        )
        self.assertEqual(it_stop.layover_str(), "3h 00m")

        it_short = Itinerary(
            origin="FRA", destination="SFO", departure_date="2026-12-15",
            return_date="2026-12-22", cabin="business", stops=1,
            stop_city="LIS", marketing_flight_numbers="TP 123 / TP 456",
            airlines="TAP Air Portugal", journey_time_minutes=960,
            layover_minutes=90, per_ticket_price_cents=120000,
            currency="EUR", booking_url="https://example.com"
        )
        self.assertEqual(it_short.layover_str(), "1h 30m")


class PriceHistoryTests(unittest.TestCase):
    def test_price_history_entry_verdict_falling(self):
        entry = Itinerary(
            origin="FRA", destination="SFO", departure_date="2026-12-15",
            return_date="2026-12-22", cabin="business", stops=0,
            stop_city="DIRECT", marketing_flight_numbers="LH 456",
            airlines="Lufthansa", journey_time_minutes=695,
            layover_minutes=0, per_ticket_price_cents=150000,
            currency="EUR", booking_url="https://example.com"
        )
        # We need to use the PriceHistoryEntry class for verdict testing
        from flightwatch.recrawl import PriceHistoryEntry
        hist = PriceHistoryEntry(
            key=("FRA", "DIRECT", "LH 456"),
            first_seen="2026-12-01",
            prices={
                "2026-12-01": 150000,
                "2026-12-02": 145000,
                "2026-12-03": 140000,
                "2026-12-04": 135000,
            },
            direct=True,
            origin="FRA",
            destination="SFO",
            cabin="business",
            airlines="Lufthansa",
            flight_numbers="LH 456",
        )
        self.assertEqual(hist.verdict(), "falling")

    def test_price_history_entry_verdict_rising(self):
        from flightwatch.recrawl import PriceHistoryEntry
        hist = PriceHistoryEntry(
            key=("FRA", "DIRECT", "LH 456"),
            first_seen="2026-12-01",
            prices={
                "2026-12-01": 150000,
                "2026-12-02": 155000,
                "2026-12-03": 160000,
                "2026-12-04": 165000,
            },
            direct=True,
            origin="FRA",
            destination="SFO",
            cabin="business",
            airlines="Lufthansa",
            flight_numbers="LH 456",
        )
        self.assertEqual(hist.verdict(), "rising")

    def test_price_history_entry_verdict_flat(self):
        from flightwatch.recrawl import PriceHistoryEntry
        hist = PriceHistoryEntry(
            key=("FRA", "DIRECT", "LH 456"),
            first_seen="2026-12-01",
            prices={
                "2026-12-01": 150000,
                "2026-12-02": 150000,
                "2026-12-03": 150000,
            },
            direct=True,
            origin="FRA",
            destination="SFO",
            cabin="business",
            airlines="Lufthansa",
            flight_numbers="LH 456",
        )
        self.assertEqual(hist.verdict(), "flat")

    def test_price_history_entry_verdict_volatile(self):
        from flightwatch.recrawl import PriceHistoryEntry
        hist = PriceHistoryEntry(
            key=("FRA", "DIRECT", "LH 456"),
            first_seen="2026-12-01",
            prices={
                "2026-12-01": 150000,
                "2026-12-02": 120000,  # -20%
                "2026-12-03": 180000,  # +50%
                "2026-12-04": 130000,  # -28%
            },
            direct=True,
            origin="FRA",
            destination="SFO",
            cabin="business",
            airlines="Lufthansa",
            flight_numbers="LH 456",
        )
        self.assertEqual(hist.verdict(), "volatile")

    def test_price_history_entry_insufficient_data(self):
        from flightwatch.recrawl import PriceHistoryEntry
        hist = PriceHistoryEntry(
            key=("FRA", "DIRECT", "LH 456"),
            first_seen="2026-12-01",
            prices={"2026-12-01": 150000},
            direct=True,
            origin="FRA",
            destination="SFO",
            cabin="business",
            airlines="Lufthansa",
            flight_numbers="LH 456",
        )
        self.assertEqual(hist.verdict(), "insufficient data")


class RecrawlReportTests(unittest.TestCase):
    def setUp(self):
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
            out_dir="/tmp/test",
        )

    def test_report_caption(self):
        report = RecrawlReport(
            spec=self.spec,
            run_date="2026-12-01",
            timestamp="2026-12-01T12:00:00+00:00",
            itineraries=[],
            no_fares_origins=[],
            errors=[],
        )
        caption = report.caption()
        self.assertIn("FRA → SFO", caption)
        self.assertIn("2026-12-15", caption)
        self.assertIn("2026-12-22", caption)
        self.assertIn("Business", caption)
        self.assertIn("3", caption)  # passengers
        self.assertIn("1 stop", caption)
        self.assertIn("180 min", caption)
        self.assertIn("EUR", caption)

    def test_write_report_md(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir)
            report = RecrawlReport(
                spec=self.spec,
                run_date="2026-12-01",
                timestamp="2026-12-01T12:00:00+00:00",
                itineraries=[],
                no_fares_origins=[],
                errors=[],
            )
            path = report.write_report_md(out_dir)
            self.assertTrue(path.exists())
            content = path.read_text()
            self.assertIn("No itineraries found", content)

    def test_write_report_md_with_itineraries(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir)
            it = Itinerary(
                origin="FRA", destination="SFO", departure_date="2026-12-15",
                return_date="2026-12-22", cabin="business", stops=0,
                stop_city="DIRECT", marketing_flight_numbers="LH 456",
                airlines="Lufthansa", journey_time_minutes=695,
                layover_minutes=0, per_ticket_price_cents=150000,
                currency="EUR", booking_url="https://example.com"
            )
            report = RecrawlReport(
                spec=self.spec,
                run_date="2026-12-01",
                timestamp="2026-12-01T12:00:00+00:00",
                itineraries=[it],
                no_fares_origins=[],
                errors=[],
            )
            path = report.write_report_md(out_dir)
            content = path.read_text()
            self.assertIn("Ranked itineraries", content)
            self.assertIn("LH 456", content)
            self.assertIn("Lufthansa", content)
            self.assertIn("1500.00 EUR", content)
            self.assertIn("4500.00 EUR", content)  # pax total for 3


class RecrawlIntegrationTests(unittest.TestCase):
    """Integration test using recorded HTML fixtures."""

    def _make_fake_transport(self, fixture_name: str):
        """Create a fake transport that returns a recorded HTML fixture."""
        fixture_path = os.path.join(_FIXTURES, fixture_name)
        with open(fixture_path, encoding="utf-8", errors="replace") as f:
            html = f.read()

        def transport(url: str, timeout: float) -> str:
            return html

        return transport

    def test_recrawl_with_fixture(self):
        """Test recrawl using the recorded one-way fixture."""
        # The one-way fixture is for 2026-12-05 FRA->SFO
        # We'll use it as a mock for our recrawl test
        with tempfile.TemporaryDirectory() as tmpdir:
            spec = RecrawlSpec(
                origins=["FRA"],
                destination="SFO",
                departure_date="2026-12-05",
                return_date="2026-12-12",
                cabin="economy",
                currency="EUR",
                max_stops=1,
                max_layover_min=180,
                passengers=1,
                out_dir=tmpdir,
            )

            # Use the fixture directly
            fake_transport = self._make_fake_transport("one-way-2026-12-05.html")

            watch = _build_watch_for_origin(spec, "FRA")
            points = fetch_day(watch, spec.departure_date, transport=fake_transport, timeout=5)

            # Verify we got some points
            self.assertTrue(points)

            # Test itinerary extraction. The one-way fixture carries no
            # return legs, so every candidate is filtered out as an
            # unverifiable return and nothing is presented as bookable. One
            # recorded candidate has an outbound connection the payload
            # cannot time exactly; that price is rejected by the outbound
            # layover check, which is distinct from lacking return
            # verification.
            itineraries, filtered, unverified = _extract_itineraries(points, spec, watch)
            self.assertEqual(itineraries, [])
            self.assertTrue(filtered)
            self.assertTrue(
                all(
                    "return leg not present" in f.reason
                    or "cannot be computed from the payload" in f.reason
                    for f in filtered
                ),
                "a payload without return legs rejects every price",
            )
            self.assertEqual(unverified, sum(
                1 for f in filtered if "return leg not present" in f.reason
            ))


# Import Path for the test
from pathlib import Path


if __name__ == "__main__":
    unittest.main(verbosity=2)