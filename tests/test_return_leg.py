"""Offline tests for the return-leg completion module.

The batchexecute parsing is pure string -> candidate, so these tests feed the
module the same wire shape the live flow captures (a `)]}'` header, a
length-prefixed JSON line, and a `wrb.fr` item whose third field is an
escaped JSON payload containing self-contained selection records). The
browser flow itself is exercised through an injected fake `browser_factory`,
so the wiring (capture -> parse -> candidates) is tested without a browser.
"""

import json
import unittest
from unittest import mock

from flightwatch.fetch import LegInfo, layover_minutes_between_legs
from flightwatch.return_leg import (
    ReturnFlowError,
    ReturnLegCandidate,
    _decode_batchexecute,
    _is_selection_record,
    complete_return_selection,
    parse_return_candidates,
)


def _leg(origin, dest, date, dep, arr, block, carrier, number):
    """A live-shaped 33-element leg record (the wire shape the parser reads)."""
    dep_h, dep_m = dep
    arr_h, arr_m = arr
    leg = [None] * 33
    leg[3] = origin
    leg[6] = dest
    leg[8] = [dep_h, dep_m]
    leg[10] = [arr_h, arr_m]
    leg[11] = block
    leg[20] = [int(date[:4]), int(date[5:7]), int(date[8:10])]
    leg[21] = [int(date[:4]), int(date[5:7]), int(date[8:10])]
    # The marketing-airline element: `[code, number, None, name]` with the
    # number as a string, the shape the live payload carries.
    leg[23] = [carrier, str(number), None, carrier]
    return leg


def _record(legs, price, token="tok", airlines=("Lufthansa",)):
    """A self-contained selection record: [itinerary, price-pair, ...]."""
    itinerary = [None] * 30
    itinerary[1] = list(airlines)
    itinerary[2] = legs
    return [itinerary, [[None, price], token], None, True]


def _batchexecute(inner_payload):
    """Wrap an inner payload in the batchexecute wire shape."""
    inner = json.dumps(inner_payload)
    line = json.dumps([["wrb.fr", None, inner]])
    return f")]}}'\n{len(line)}\n{line}\n"


def _return_inner(return_legs, price=3612):
    """An inner payload whose selection section carries the return legs."""
    inner = [None] * 32
    inner[3] = [[_record(return_legs, price)], 63, False, False, [1]]
    return inner


def _roundtrip_return_legs():
    """SFO->FRA nonstop on the return date."""
    return [_leg("SFO", "FRA", "2027-01-08", (10, 0), (5, 55), 655, "LH", 453)]


class DecodeTests(unittest.TestCase):
    def test_decode_batchexecute(self):
        body = _batchexecute([1, 2, 3])
        payloads = _decode_batchexecute(body)
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0][0][2], json.dumps([1, 2, 3]))

    def test_decode_empty_body(self):
        self.assertEqual(_decode_batchexecute(""), [])
        self.assertEqual(_decode_batchexecute(")]}'\n"), [])


class SelectionRecordTests(unittest.TestCase):
    def test_is_selection_record(self):
        rec = _record([_leg("SFO", "FRA", "2027-01-08", (10, 0), (5, 55), 655, "LH", 453)], 3612)
        self.assertTrue(_is_selection_record(rec))

    def test_rejects_record_without_price(self):
        rec = _record([_leg("SFO", "FRA", "2027-01-08", (10, 0), (5, 55), 655, "LH", 453)], 3612)
        rec[1] = [None, "token"]  # not a price pair
        self.assertFalse(_is_selection_record(rec))

    def test_rejects_short_record(self):
        self.assertFalse(_is_selection_record([1, 2]))


class ParseReturnCandidatesTests(unittest.TestCase):
    def test_parses_return_leg(self):
        legs = _roundtrip_return_legs()
        body = _batchexecute(_return_inner(legs))
        cands = parse_return_candidates(body, destination="SFO", origin="FRA")
        self.assertEqual(len(cands), 1)
        cand = cands[0]
        self.assertEqual(cand.price_units, 3612)
        self.assertEqual(cand.price_token, "tok")
        self.assertEqual(cand.airlines, ["Lufthansa"])
        self.assertEqual(len(cand.legs), 1)
        leg = cand.legs[0]
        self.assertEqual(leg.origin, "SFO")
        self.assertEqual(leg.destination, "FRA")
        self.assertEqual(leg.date, "2027-01-08")
        self.assertEqual(leg.carrier, "LH")
        self.assertEqual(leg.flight_number, "453")

    def test_ignores_outbound_direction(self):
        # An outbound-selection record (FRA->SFO) in the same response must
        # not be presented as a return candidate.
        legs = [_leg("FRA", "SFO", "2026-12-31", (11, 15), (14, 5), 710, "LH", 454)]
        inner = [None] * 32
        inner[2] = [[_record(legs, 3612)], None, False, False, [1]]
        body = _batchexecute(inner)
        cands = parse_return_candidates(body, destination="SFO", origin="FRA")
        self.assertEqual(cands, [])

    def test_two_leg_return(self):
        legs = [
            _leg("SFO", "JFK", "2027-01-08", (20, 10), (5, 8), 178, "B6", 816),
            _leg("JFK", "FRA", "2027-01-08", (9, 25), (5, 55), 450, "DE", 2017),
        ]
        body = _batchexecute(_return_inner(legs))
        cands = parse_return_candidates(body, destination="SFO", origin="FRA")
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0].stop_count(), 1)
        # Same-day connection: 09:25 - 05:08 = 4 h 17 min.
        self.assertEqual(layover_minutes_between_legs(cands[0].legs), 257)

    def test_unparseable_leg_is_skipped_not_guessed(self):
        # A leg with no endpoints at all is not a leg; the candidate must be
        # dropped, never synthesized.
        bad = [None] * 33
        bad[8] = None
        bad[10] = None
        bad[11] = None
        body = _batchexecute(_return_inner([bad]))
        cands = parse_return_candidates(body, destination="SFO", origin="FRA")
        self.assertEqual(cands, [])

    def test_no_return_in_response(self):
        inner = [None] * 32
        body = _batchexecute(inner)
        cands = parse_return_candidates(body, destination="SFO", origin="FRA")
        self.assertEqual(cands, [])


class CompleteReturnSelectionTests(unittest.TestCase):
    def test_flow_error_when_playwright_missing(self):
        import builtins
        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name.startswith("playwright"):
                raise ImportError("no playwright")
            return real_import(name, *args, **kwargs)

        with mock.patch.object(builtins, "__import__", fake_import):
            with self.assertRaises(ReturnFlowError):
                complete_return_selection("https://example.com", "SFO", "FRA", timeout=1)


class _FakePlaywright:
    """A sync_playwright stand-in that records which browser path ran."""

    def __init__(self, connect_raises: Exception | None = None):
        self.calls: list[str] = []
        self._connect_raises = connect_raises
        self.chromium = self

    def connect_over_cdp(self, url, timeout=None):
        self.calls.append(f"connect_over_cdp:{url}")
        if self._connect_raises is not None:
            raise self._connect_raises
        raise AssertionError("connect should not succeed in these tests")

    def launch(self, headless=None, args=None, executable_path=None):
        self.calls.append("launch")
        raise RuntimeError("no chromium in the offline test environment")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FlowTransportSelectionTests(unittest.TestCase):
    """The flow's browser choice: obscura default, chromium fallback."""

    def test_explicit_chromium_skips_the_cdp_probe(self):
        # transport="chromium" must go straight to the launch path; the
        # resolution never asks Obscura.
        with mock.patch("flightwatch.return_leg.resolve_transport", return_value="chromium") as rt, \
             mock.patch("flightwatch.return_leg.cdp_endpoint_reachable") as reach, \
             mock.patch("playwright.sync_api.sync_playwright") as sp:
            pw = _FakePlaywright()
            sp.return_value.__enter__ = lambda self: pw
            sp.return_value.__exit__ = lambda self, *a: False
            with self.assertRaises(ReturnFlowError):
                complete_return_selection("https://example.com", "SFO", "FRA",
                                          timeout=0.1, transport="chromium")
        reach.assert_not_called()
        self.assertEqual(pw.calls.count("launch"), 2)  # bundled + system path

    def test_unreachable_cdp_falls_back_to_chromium(self):
        # Obscura chosen but the endpoint dead: a clear fallback to the
        # launched chromium browser, never a crash.
        with mock.patch("flightwatch.return_leg.resolve_transport", return_value="obscura"), \
             mock.patch("flightwatch.return_leg.cdp_endpoint_reachable", return_value=False), \
             mock.patch("playwright.sync_api.sync_playwright") as sp:
            pw = _FakePlaywright()
            sp.return_value.__enter__ = lambda self: pw
            sp.return_value.__exit__ = lambda self, *a: False
            with self.assertRaises(ReturnFlowError):
                complete_return_selection("https://example.com", "SFO", "FRA", timeout=0.1)
        self.assertIn("launch", pw.calls)

    def test_obscura_connect_failure_falls_back_to_chromium(self):
        # The endpoint answers the probe but refuses the CDP connection:
        # the flow still falls back rather than dying.
        with mock.patch("flightwatch.return_leg.resolve_transport", return_value="obscura"), \
             mock.patch("flightwatch.return_leg.cdp_endpoint_reachable", return_value=True), \
             mock.patch("playwright.sync_api.sync_playwright") as sp:
            pw = _FakePlaywright(connect_raises=Exception("refused"))
            sp.return_value.__enter__ = lambda self: pw
            sp.return_value.__exit__ = lambda self, *a: False
            with self.assertRaises(ReturnFlowError):
                complete_return_selection("https://example.com", "SFO", "FRA", timeout=0.1)
        self.assertIn("launch", pw.calls)

    def test_browser_factory_path_is_unchanged(self):
        # An injected browser_factory keeps driving the flow verbatim.
        launched = []

        def factory(pw):
            launched.append(pw)
            raise RuntimeError("factory browser is dead")

        with self.assertRaises(Exception):
            complete_return_selection("https://example.com", "SFO", "FRA",
                                      timeout=0.1, browser_factory=factory)


if __name__ == "__main__":
    unittest.main()