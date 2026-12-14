"""Regression tests for the three SIN-PVG recrawl defects (2026-12-14).

1. Carrier/flight-number extraction: a leg flown by an alphanumeric-coded
   carrier (Spring Airlines `9C`, JetBlue `B6`) parsed to `Unknown` / `?` in
   the report even though the payload carries `[code, number, None, name]`.
   The recorded-fixture test in `tests/fixtures/sin-pvg-2027-02-07.html`
   mirrors the verified Spring 9C 8552 SIN->PVG fare (6:30 -> 11:45, 5h15m,
   $339) with its return leg, and the recrawl must surface the identity.

2. Booking URL dates: `_build_booking_url` built the link from the watch
   window's start date (today at run time) instead of the spec's fixed
   departure/return dates, emitting a today-to-today search.

3. Proxy wiring: the recrawl had no first-class proxy option, so a
   code-first search could not run through the residential proxy without a
   hand-started external obscura. `--proxy` (CLI) / FLIGHTWATCH_OBSCURA_PROXY
   / OBSCURA_PROXY now resolve into the `obscura serve --proxy` invocation,
   and a credential-carrying endpoint must never land in a tracked file, a
   report, or a log line.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flightwatch.cli import build_parser
from flightwatch.fetch import (
    LegInfo,
    _carrier_from_leg,
    _leg_carrier_name,
    _leg_flight_number,
    fetch_day,
)
from flightwatch.prices import PricePoint
from flightwatch.recrawl import (
    RecrawlSpec,
    _build_booking_url,
    _build_watch_for_origin,
    _carriers_for,
    _extract_itineraries,
    _select_fetch_transport,
)
from flightwatch import obscura

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
_FIXTURES = os.path.join(HERE, "fixtures")

# A credential-carrying endpoint used only as a test input: the value itself
# is fake, and no test may write it into a tracked file.
_FAKE_PROXY = "socks5://test-user:test-pass@proxy.example.invalid:9135"


def _leg(code, number, name):
    """A 33-element recorded-payload leg carrying a marketing-airline slot."""
    leg = [None] * 33
    leg[3] = "SIN"
    leg[4] = "Singapore Changi"
    leg[5] = "Shanghai Pudong"
    leg[6] = "PVG"
    leg[23] = [code, number, None, name]
    return leg


class CarrierCodeShapeTests(unittest.TestCase):
    """Defect 1 (fetch layer): alphanumeric carrier codes must parse."""

    def test_spring_9c_leg_extracts_code_number_and_name(self):
        leg = _leg("9C", "8552", "Spring Airlines")
        self.assertEqual(_carrier_from_leg(leg), "9C")
        self.assertEqual(_leg_flight_number(leg), "8552")
        self.assertEqual(_leg_carrier_name(leg), "Spring Airlines")

    def test_jetblue_b6_leg_extracts(self):
        # The recorded one-way fixture's JFK->SFO JetBlue leg (B6 115) parsed
        # to carrier '' / flight number '' before the fix.
        leg = _leg("B6", "115", "JetBlue")
        self.assertEqual(_carrier_from_leg(leg), "B6")
        self.assertEqual(_leg_flight_number(leg), "115")
        self.assertEqual(_leg_carrier_name(leg), "JetBlue")

    def test_alpha_codes_still_extract(self):
        leg = _leg("LH", "492", "Lufthansa")
        self.assertEqual(_carrier_from_leg(leg), "LH")
        self.assertEqual(_leg_flight_number(leg), "492")
        self.assertEqual(_leg_carrier_name(leg), "Lufthansa")

    def test_non_carrier_shapes_do_not_match(self):
        # A pure number is not a carrier; lowercase is not an IATA code.
        self.assertEqual(_carrier_from_leg([None, ["123", "492", None, "x"]]), "")
        self.assertEqual(_leg_flight_number([None, ["123", "492", None, "x"]]), "")
        self.assertEqual(_carrier_from_leg([None, ["lh", "492", None, "x"]]), "")

    def test_legs_without_airline_slot_yield_empty(self):
        leg = [None] * 33
        leg[3] = "SIN"
        leg[6] = "PVG"
        self.assertEqual(_carrier_from_leg(leg), "")
        self.assertEqual(_leg_flight_number(leg), "")
        self.assertEqual(_leg_carrier_name(leg), "")


class CarriersForTests(unittest.TestCase):
    """Defect 1 (report): display names join once per carrier; never invented."""

    def _info(self, carrier, number, name=""):
        return LegInfo(
            origin="SIN", destination="PVG", date="2027-02-07",
            depart_time="06:30", arrive_time="11:45", duration_minutes=315,
            carrier=carrier, flight_number=number, carrier_name=name,
        )

    def test_same_carrier_joins_once_by_name(self):
        legs = [
            self._info("9C", "8552", "Spring Airlines"),
            self._info("9C", "8553", "Spring Airlines"),
        ]
        self.assertEqual(_carriers_for(legs), "Spring Airlines")

    def test_mixed_carriers_take_payload_names(self):
        legs = [
            self._info("TP", "575", "Tap Air Portugal"),
            self._info("DE", "2016", "Condor"),
        ]
        self.assertEqual(_carriers_for(legs), "Tap Air Portugal / Condor")

    def test_code_fallback_when_payload_has_no_name(self):
        self.assertEqual(_carriers_for([self._info("SQ", "828")]), "SQ")

    def test_no_carrier_is_unknown_never_invented(self):
        self.assertEqual(_carriers_for([self._info("", "")]), "Unknown")
        self.assertEqual(_carriers_for([]), "Unknown")


class RecordedSinPvgFixtureTests(unittest.TestCase):
    """Defect 1 end-to-end: the recorded SIN->PVG payload names its carrier."""

    def test_spring_itinerary_surfaces_carrier_flight_numbers_and_dates(self):
        with open(os.path.join(_FIXTURES, "sin-pvg-2027-02-07.html"),
                  encoding="utf-8", errors="replace") as fh:
            html = fh.read()
        spec = RecrawlSpec(
            origins=["SIN"], destination="PVG",
            departure_date="2027-02-07", return_date="2027-02-10",
            cabin="economy", currency="USD", max_stops=0,
            max_layover_min=0, passengers=3, out_dir="/tmp/test",
        )
        watch = _build_watch_for_origin(spec, "SIN")
        points = fetch_day(
            watch, spec.departure_date,
            transport=lambda url, timeout: html, timeout=5,
        )
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0].carrier, "9C")
        itineraries, filtered, _unverified = _extract_itineraries(
            points, spec, watch,
        )
        self.assertEqual(filtered, [])
        self.assertEqual(len(itineraries), 1)
        it = itineraries[0]
        self.assertEqual(it.airlines, "Spring Airlines")
        self.assertEqual(it.return_airlines, "Spring Airlines")
        self.assertEqual(it.marketing_flight_numbers, "9C 8552 out, 9C 8553 return")
        self.assertEqual(it.return_flight_numbers, "9C 8553")
        self.assertEqual(it.per_ticket_price_cents, 33900)
        # Defect 2, same record: the booking link carries the spec dates.
        self.assertIn("from+2027-02-07+to+2027-02-10", it.booking_url)


class BookingUrlTests(unittest.TestCase):
    """Defect 2: the booking link must use the spec's fixed dates."""

    def test_uses_spec_dates_not_watch_window_start(self):
        spec = RecrawlSpec(
            origins=["SIN"], destination="PVG",
            departure_date="2027-02-07", return_date="2027-02-10",
            cabin="economy", currency="USD", max_stops=0,
            max_layover_min=0, passengers=3, out_dir="/tmp/test",
        )
        watch = _build_watch_for_origin(spec, "SIN")
        point = PricePoint(
            watch_id=watch.watch_id, departure_date="2027-02-07",
            stop_count=0, cabin="economy", price_cents=33900,
            currency="USD", captured_at="2026-12-14T00:00:00+00:00",
            carrier="9C", return_date="", total_duration_minutes=315,
            source="google_flights", transport="obscura",
            itinerary_id="tok-1",
        )
        url = _build_booking_url(watch, point, spec.departure_date, spec.return_date)
        # The spec's dates, not the window's first date (today at run time).
        self.assertIn("from+2027-02-07+to+2027-02-10", url)
        self.assertIn("roundtrip", url)
        self.assertIn("nonstop", url)
        # The old defect's today-to-today shape must not reappear.
        self.assertNotIn("from+2026-12-14", url)


class ProxyResolutionTests(unittest.TestCase):
    """Defect 3: --proxy / env resolve into the serve invocation, nothing else."""

    def test_explicit_proxy_wins(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(obscura.resolve_proxy(_FAKE_PROXY), _FAKE_PROXY)

    def test_env_names_resolve(self):
        with mock.patch.dict(os.environ, {obscura.ENV_PROXY: _FAKE_PROXY}, clear=True):
            self.assertEqual(obscura.resolve_proxy(), _FAKE_PROXY)
        with mock.patch.dict(os.environ, {obscura.ENV_PROXY_INSTALLER: _FAKE_PROXY}, clear=True):
            self.assertEqual(obscura.resolve_proxy(), _FAKE_PROXY)

    def test_flightwatch_env_wins_over_installer_name(self):
        other = "socks5://other:pass@elsewhere.invalid:1080"
        env = {obscura.ENV_PROXY: _FAKE_PROXY, obscura.ENV_PROXY_INSTALLER: other}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(obscura.resolve_proxy(), _FAKE_PROXY)

    def test_no_configuration_means_no_proxy(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(obscura.resolve_proxy())
            self.assertIsNone(obscura.resolve_proxy(""))
            self.assertIsNone(obscura.resolve_proxy("   "))

    def test_serve_args_carry_proxy_only_when_resolved(self):
        self.assertEqual(
            obscura.obscura_serve_args(),
            ["obscura", "serve", "--stealth", "--port", "9333"],
        )
        args = obscura.obscura_serve_args(proxy=_FAKE_PROXY)
        self.assertEqual(args[-2:], ["--proxy", _FAKE_PROXY])

    def test_cli_flag_is_parsed(self):
        args = build_parser().parse_args(
            ["recrawl", "--spec", "spec.json", "--proxy", _FAKE_PROXY]
        )
        self.assertEqual(args.proxy, _FAKE_PROXY)

    def test_cli_flag_defaults_to_none(self):
        args = build_parser().parse_args(["recrawl", "--spec", "spec.json"])
        self.assertIsNone(args.proxy)


class ProxyRedactionTests(unittest.TestCase):
    """Defect 3: a credential must never land in output or in the repo."""

    def test_redact_strips_userinfo(self):
        self.assertEqual(
            obscura.redact_proxy(_FAKE_PROXY),
            "socks5://***@proxy.example.invalid:9135",
        )
        self.assertNotIn("test-pass", obscura.redact_proxy(_FAKE_PROXY))
        self.assertNotIn("test-user", obscura.redact_proxy(_FAKE_PROXY))

    def test_redacted_serve_command_hides_credential(self):
        cmd = obscura.obscura_serve_command_redacted(proxy=_FAKE_PROXY)
        self.assertIn("--proxy socks5://***@proxy.example.invalid:9135", cmd)
        self.assertNotIn("test-pass", cmd)

    def test_recrawl_select_log_never_prints_the_credential(self):
        args = argparse.Namespace(proxy=_FAKE_PROXY, transport=None)
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch("flightwatch.recrawl.resolve_transport",
                           return_value="http_json"):
            with redirect_stderr(buf):
                result = _select_fetch_transport(args, "SIN")
        self.assertIsNone(result)
        logged = buf.getvalue()
        self.assertIn("--proxy", logged)
        self.assertNotIn("test-pass", logged)
        self.assertNotIn("test-user", logged)

    def test_no_proxy_configuration_adds_no_log_line(self):
        args = argparse.Namespace(proxy=None, transport=None)
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch("flightwatch.recrawl.resolve_transport",
                           return_value="http_json"):
            with redirect_stderr(buf):
                _select_fetch_transport(args, "SIN")
        self.assertNotIn("--proxy", buf.getvalue())

    def test_no_credential_like_string_in_tracked_files(self):
        # The regression guard: walk the repo's tracked text files and assert
        # no credential-like proxy URL (a scheme followed by userinfo with a
        # password) is committed.
        #
        # NOTE on self-exclusion: this file deliberately defines fake
        # credential-carrying endpoints (_FAKE_PROXY and the `other` fixture)
        # to exercise the redaction code, and those literals live in a
        # tracked file by design. Before scanning, this guard strips exactly
        # those known fake endpoints from its own file's text - it does NOT
        # skip the file wholesale, so any other credential-like URL added
        # here is still caught. Every other tracked file is scanned as-is.
        # The separate "fake test credential" substring probe that used to
        # follow the URL scan was removed: it matched this file's own
        # assertNotIn literals, and the generic URL scan below already
        # covers the real-credential protection.
        repo = Path(REPO_ROOT)
        tracked = (repo / ".git").exists()
        if not tracked:
            self.skipTest("not a git checkout")
        import subprocess

        out = subprocess.run(
            ["git", "-C", str(repo), "ls-files"],
            capture_output=True, text=True, timeout=30,
        )
        if out.returncode != 0:
            self.skipTest("git ls-files unavailable")
        # Placeholder shapes the docs legitimately carry (all-caps tokens).
        allowed = {"USER:PASS@HOST:PORT", "user:pass@HOST:PORT", "user:pass@host:port", "USER:PASS@host:port"}
        bad = []
        for rel in out.stdout.splitlines():
            path = repo / rel
            if not path.is_file() or path.suffix not in {".py", ".md", ".sh", ".json", ".yml", ".yaml", ".toml"}:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="strict")
            except (UnicodeDecodeError, OSError):
                continue
            if rel == "tests/test_recrawl_proxy_and_identity.py":
                # Strip this guard's own known fake fixtures (see the NOTE
                # above); scan everything else in the file normally.
                text = text.replace(_FAKE_PROXY, "<fake-proxy-fixture>")
                text = text.replace(
                    "socks5://other:pass@elsewhere.invalid:1080",
                    "<fake-other-fixture>",
                )
            for match in re.finditer(r"(?:socks5|https?)://([^/\s\"']+)@", text):
                userinfo = match.group(1)
                if userinfo in allowed:
                    continue
                # The redacted display form carries no credential by design.
                if userinfo == "***":
                    continue
                # A documented placeholder (all-uppercase, or the literal
                # user:pass@/host:port shape) is documentation, not a secret.
                if userinfo.lower() == "user:pass":
                    continue
                if userinfo == userinfo.upper() and ":" in userinfo and "PASS" in userinfo:
                    continue
                bad.append(f"{rel}: {match.group(0)}")
        self.assertEqual(bad, [], f"credential-like strings in tracked files: {bad}")


class ProxyThroughRecrawlTests(unittest.TestCase):
    """Defect 3 end-to-end: a proxied recrawl still returns named itineraries."""

    def test_proxy_flag_does_not_change_offline_extraction(self):
        with open(os.path.join(_FIXTURES, "sin-pvg-2027-02-07.html"),
                  encoding="utf-8", errors="replace") as fh:
            html = fh.read()
        spec = RecrawlSpec(
            origins=["SIN"], destination="PVG",
            departure_date="2027-02-07", return_date="2027-02-10",
            cabin="economy", currency="USD", max_stops=0,
            max_layover_min=0, passengers=3, out_dir="/tmp/test",
        )
        watch = _build_watch_for_origin(spec, "SIN")
        with tempfile.TemporaryDirectory() as tmpdir:
            spec_path = Path(tmpdir) / "spec.json"
            spec_path.write_text(json.dumps({
                "origins": ["SIN"], "destination": "PVG",
                "departure_date": "2027-02-07", "return_date": "2027-02-10",
                "cabin": "economy", "currency": "USD", "max_stops": 0,
                "max_layover_min": 0, "passengers": 3, "out_dir": tmpdir,
            }))
            args = build_parser().parse_args(
                ["recrawl", "--spec", str(spec_path), "--proxy", _FAKE_PROXY]
            )
            # The flag is carried on the parsed args the command consumes.
            self.assertEqual(args.proxy, _FAKE_PROXY)
            self.assertEqual(resolve_proxy_from_args(args), _FAKE_PROXY)
        points = fetch_day(
            watch, spec.departure_date,
            transport=lambda url, timeout: html, timeout=5,
        )
        itineraries, _filtered, _u = _extract_itineraries(points, spec, watch)
        self.assertEqual(len(itineraries), 1)
        self.assertEqual(itineraries[0].airlines, "Spring Airlines")


def resolve_proxy_from_args(args) -> str | None:
    """The proxy the recrawl command would use for these parsed args."""
    return obscura.resolve_proxy(getattr(args, "proxy", None))


if __name__ == "__main__":
    unittest.main(verbosity=2)
