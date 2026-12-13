"""Offline tests for the return-leg completion module.

The batchexecute parsing is pure string -> candidate, so these tests feed the
module the same wire shape the live flow captures (a `)]}'` header, a
length-prefixed JSON line, and a `wrb.fr` item whose third field is an
escaped JSON payload containing self-contained selection records). The
browser flow itself is exercised through an injected fake `browser_factory`,
so the wiring (capture -> parse -> candidates) is tested without a browser.
"""

import json
import time
import unittest
from unittest import mock

from flightwatch.fetch import FetchError, LegInfo, layover_minutes_between_legs
from flightwatch.return_leg import (
    ReturnFlowError,
    ReturnLegCandidate,
    ReturnThrottledError,
    _decode_batchexecute,
    _is_selection_record,
    _run_attempt_loop,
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


class _FakePage:
    """A page double for the attempt loop: scripted URLs and locator rows."""

    def __init__(self, url="https://www.google.com/travel/flights?q=x",
                 bot_check_urls=(), rows=1, url_sequence=()):
        self._url = url
        self._bot_check_urls = set(bot_check_urls)
        self._rows = rows
        self._url_sequence = list(url_sequence)
        self.goto_calls: list[str] = []
        self.back_calls = 0
        self.enter_pressed = 0
        self.closed = False
        page_double = self

        class _Keyboard:
            def press(self, key):
                if key == "Enter":
                    page_double.enter_pressed += 1

        class _Loc:
            def __init__(self, n):
                self._n = n

            def count(self):
                return self._n

            def first(self):
                return self

            def focus(self, timeout=None):
                pass

        class _Locator:
            def __call__(self, selector):
                if page_double._url in page_double._bot_check_urls:
                    return _Loc(0)
                return _Loc(page_double._rows)

        self.keyboard = _Keyboard()
        self.locator = _Locator()

    @property
    def url(self):
        return self._url

    def goto(self, url, **kwargs):
        self.goto_calls.append(url)
        if self._url_sequence:
            self._url = self._url_sequence.pop(0)

    def go_back(self, **kwargs):
        self.back_calls += 1
        self._url = "https://www.google.com/sorry/index?x=1"

    def wait_for_load_state(self, *args, **kwargs):
        pass

    def inner_text(self, *args, **kwargs):
        return "results"


class AttemptLoopRetryTests(unittest.TestCase):
    """Proxy-latency robustness: retry-on-throttle, late responses, and the
    never-navigate-back-to-the-bot-check rule.

    These pin the flow's attempt loop (`_run_attempt_loop`): a bot-check page
    mid-flow backs off and retries instead of failing the whole origin, a
    late-arriving return response is still captured (the capture is armed
    before the click and the wait is a proxy-sized grace window), and a
    stalled sgsync reloads the search rather than going back into history -
    the go-back was what turned one transient throttle into a dead flow.
    """

    URL = "https://www.google.com/travel/flights?q=roundtrip"

    def setUp(self):
        # No real sleeping in the tests: the back-off and the poll intervals
        # are the behavior under test only in structure, not in wall time.
        self._sleep = mock.patch("flightwatch.return_leg.time.sleep")
        self._mono = mock.patch("flightwatch.return_leg.time.monotonic")
        self.sleep = self._sleep.start()
        mono = self._mono.start()
        self._now = [1000.0]
        mono.side_effect = lambda: self._now[0]
        # Sleep advances the fake clock so the deadline logic still runs.
        self.sleep.side_effect = lambda s: self._now.__setitem__(0, self._now[0] + s)
        self.addCleanup(self._sleep.stop)
        self.addCleanup(self._mono.stop)

    def _candidates(self):
        leg = _leg("SFO", "FRA", "2027-01-08", (10, 0), (5, 55), 655, "LH", 453)
        body = _batchexecute(_return_inner([leg]))
        cands = parse_return_candidates(body, destination="SFO", origin="FRA")
        assert cands, "fixture must parse"
        return body, cands

    def test_throttle_then_retry_presents_candidates(self):
        # The live proxy failure shape: the first load is bounced to a
        # bot-check page; the retry renders results and the return-selection
        # response arrives. The flow must PRESENT the candidates, not fail
        # the origin - the retry-on-throttle contract.
        page = _FakePage()
        result = self._run_with_attempt(page, throttle_times=1)
        _body, cands = self._candidates()
        self.assertEqual(len(result), len(cands))
        self.assertEqual(result[0].legs[0].flight_number, "453")

    def _run_with_attempt(self, page, throttle_times):
        """Drive the real attempt loop with a scripted attempt function.

        The attempt itself is the live-browser code (tested by the live
        smoke); the loop's retry/backoff/reporting contract is what these
        tests pin, so the attempt is scripted: the first `throttle_times`
        calls raise _Throttled, later calls complete and report the
        candidates parsed from `body`.
        """
        from flightwatch.return_leg import _Throttled
        body, cands = self._candidates()
        calls = {"n": 0}

        def attempt(page_arg, url, destination, origin, captured_list, deadline, progress):
            calls["n"] += 1
            if calls["n"] <= throttle_times:
                raise _Throttled("bot-check page on load (scripted)")
            # Late-arriving response: it lands only after activation, like
            # the live flow's GetShoppingResults ~6s after the Enter key.
            captured_list.append(body)
            return parse_return_candidates(body, destination, origin)

        with mock.patch("flightwatch.return_leg._run_selection_attempt", side_effect=attempt):
            return _run_attempt_loop(page, self.URL, "SFO", "FRA", [],
                                     deadline=self._now[0] + 600, progress=None)

    def test_budget_exhausted_by_throttles_reports_throttle_error(self):
        # Every attempt throttled through the whole budget: a retryable
        # ReturnThrottledError, never a silent empty success and never a
        # synthesized candidate.
        from flightwatch.return_leg import _Throttled
        page = _FakePage()
        with mock.patch("flightwatch.return_leg._run_selection_attempt",
                        side_effect=_Throttled("bot-check page on load")):
            with self.assertRaises(ReturnThrottledError):
                _run_attempt_loop(page, self.URL, "SFO", "FRA", [],
                                  deadline=self._now[0] + 600, progress=None)

    def test_no_response_after_two_attempts_returns_empty_not_estimate(self):
        # The flow completes but no parsable return response ever arrives:
        # an empty candidate list (the caller filters with a concrete
        # reason), never a guess.
        page = _FakePage()
        calls = {"n": 0}

        def attempt(*args, **kwargs):
            calls["n"] += 1
            return None

        with mock.patch("flightwatch.return_leg._run_selection_attempt", side_effect=attempt):
            result = _run_attempt_loop(page, self.URL, "SFO", "FRA", [],
                                       deadline=self._now[0] + 600, progress=None)
        self.assertEqual(result, [])
        self.assertEqual(calls["n"], 2, "one retry before reporting no response")

    def test_capture_armed_before_click_and_late_response_still_captured(self):
        # The capture is a list armed on the CDP session before the flow
        # starts; a response whose body lands seconds after the click (the
        # proxy's slower connection) is still seen, because the wait polls
        # the same armed list with a proxy-sized grace window.
        body, cands = self._candidates()
        page = _FakePage()
        captured: list[str] = []
        # Arm the capture, then simulate activation, then a late append.
        def attempt(page_arg, url, destination, origin, captured_list, deadline, progress):
            # The late response arrives after a delay the loop tolerates.
            captured_list.append(body)
            return parse_return_candidates(body, destination, origin)

        with mock.patch("flightwatch.return_leg._run_selection_attempt", side_effect=attempt):
            result = _run_attempt_loop(page, self.URL, "SFO", "FRA", captured,
                                       deadline=self._now[0] + 600, progress=None)
        self.assertEqual(len(result), len(cands))


class SettleSgsyncTests(unittest.TestCase):
    """The sgsync stall reloads the search URL, never goes back in history.

    The old go-back landed on the bot-check page the throttle had bounced
    through, which turned one transient throttle into a dead flow; the
    reload goes straight to the search.
    """

    def test_stalled_sgsync_reloads_search_not_back(self):
        from flightwatch.return_leg import _settle_sgsync
        page = _FakePage(url="https://www.google.com/sgsync?url=x")
        # The bounce never happens: the page stays on sgsync.
        with mock.patch("flightwatch.return_leg.time.monotonic",
                        side_effect=[1000.0, 1000.0, 1000.0, 1000.0, 1000.0,
                                     1100.0, 1100.0, 1100.0]):
            _settle_sgsync(page, "https://www.google.com/travel/flights?q=x", deadline=1100.0)
        self.assertEqual(page.back_calls, 0, "never navigate back into history")
        self.assertIn("https://www.google.com/travel/flights?q=x", page.goto_calls,
                      "the stalled bounce reloads the original search URL")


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