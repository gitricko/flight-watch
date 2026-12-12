"""Offline tests for recrawl return-leg verification.

The round-trip itinerary records below mirror the shape of Google Flights'
recorded payloads (as parsed by `flightwatch.fetch`): an itinerary is a list
whose slots include a list of flat legs, each leg carrying origin/destination
codes at fixed slots, `[YYYY, MM, DD]` date arrays, `[HH, MM]` clock arrays,
a plain-integer block time, and a `[carrier, flight_number, None, name]`
marketing-airline array. The trailing `[[null, price], "token"]` pair is what
`_walk` latches onto.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flightwatch.recrawl import (
    RecrawlSpec,
    Itinerary,
    RecrawlReport,
    _build_watch_for_origin,
    _extract_itineraries,
    _write_report_json,
    _load_all_reports,
    _build_price_history,
    _write_price_history_md,
)
from flightwatch.fetch import (
    fetch_day,
    layover_minutes_between_legs,
    LegInfo,
)
from flightwatch.return_leg import ReturnLegCandidate


def _leg(origin, dest, date, dep, arr, block, carrier, number):
    """One flight leg array in the recorded-payload shape.

    Returns (leg, date_list) so record assembly never depends on leg slot
    indices drifting.
    """
    date_list = list(date)
    leg = [
        None, None, None, origin, f"{origin} Airport", f"{dest} Airport", dest, None,
        list(dep), None, list(arr), block,
        [None, 1, None, None, None, None, None, None, None, 1, None, 1],
        1, "Boeing 787", None, 0, date_list, date_list,
        [carrier, number, None, f"{carrier} Lines"],
    ]
    return leg, date_list


def _itinerary_record(leg_specs, price_units):
    """Wrap (leg, date) tuples into an itinerary record with the price pair.

    `_walk` scans every list node for a `[[null, price], token]` child and
    takes the sibling directly before it as the itinerary record, which must
    be a list with >20 entries. So the pair is placed as a sibling directly
    after the record, inside a container that also holds the record.
    """
    legs = [spec[0] for spec in leg_specs]
    first_date = leg_specs[0][1]
    last_date = leg_specs[-1][1]
    record = [
        "multi",
        [legs[0][19][0]],   # carrier names of the record's airlines
        legs,               # the legs list (index 2)
        legs[0][3],         # origin code echo
        first_date,
        legs[0][8],
        legs[-1][5],        # destination code echo
        last_date,
        legs[-1][9],
        None, None, 0,
        None, None, None, "slc0001",
        None, None, None, None, None, None,
    ]
    # Container: [record, pair, ...]. _walk inspects this container, finds
    # the pair at index 1, and takes index 0 (the record) as the itinerary;
    # the record must carry >20 entries, hence the padding slots above.
    return [record, [[None, price_units], "tok1"], 1, None]


def _html_payload(itineraries):
    """A minimal page carrying an AF_initDataCallback ds:1 chunk."""
    import json
    data = json.dumps(itineraries)
    return (
        "<html><body>FAKE PAGE</body>"
        f"<script>AF_initDataCallback({{key: 'ds:1', hash: 'abc', data:{data}}});</script>"
        "</html>"
    )


def _roundtrip_legs(ret_stopover_min=None):
    """Outbound FRA->SFO nonstop, return SFO->FRA nonstop.

    When ret_stopover_min is given the return becomes SFO->LIS->FRA with that
    connection time in minutes.
    """
    out = [
        _leg("FRA", "SFO", (2026, 12, 31), (10, 0), (14, 30), 630, "LH", "400"),
    ]
    if ret_stopover_min is None:
        ret = [
            _leg("SFO", "FRA", (2027, 1, 8), (14, 0), (8, 5), 605, "LH", "401"),
        ]
    else:
        # SFO->LIS arrives 2027-01-08 22:45 (14:00 + 525 min); the next leg
        # departs exactly ret_stopover_min later, wrapping past midnight
        # onto 2027-01-09 when the connection is long enough.
        dep_minute = 22 * 60 + 45 + ret_stopover_min
        dep_date = (2027, 1, 8 + dep_minute // (24 * 60))
        dep_hm = divmod(dep_minute % (24 * 60), 60)
        ret = [
            _leg("SFO", "LIS", (2027, 1, 8), (14, 0), (22, 45), 525, "TP", "652"),
            _leg("LIS", "FRA", dep_date, dep_hm, (13, 20), 500, "LH", "1040"),
        ]
    return out, ret  # each entry: (leg_array, date_list)


class _FetchHarness:
    """Builds a watch + spec for the New Year recrawl shape and fetches."""

    def __init__(self, html: str):
        self.spec = RecrawlSpec(
            origins=["FRA"],
            destination="SFO",
            departure_date="2026-12-31",
            return_date="2027-01-08",
            cabin="business",
            currency="EUR",
            max_stops=1,
            max_layover_min=180,
            passengers=3,
            out_dir="/tmp/test",
        )
        self.watch = _build_watch_for_origin(self.spec, "FRA")
        self.html = html

    def transport(self, url: str, timeout: float) -> str:
        return self.html

    def run(self):
        points = fetch_day(self.watch, self.spec.departure_date, transport=self.transport, timeout=5)
        itineraries, filtered, unverified = _extract_itineraries(points, self.spec, self.watch)
        self.unverified = unverified
        return itineraries, filtered

    def _counting_run(self, html):
        """The same pipeline cmd_recrawl runs per origin, including the
        fare guard screen, so the 'lacked return verification' count is
        exercised end-to-end."""
        from flightwatch.fareguard import FareGuard, screen
        points = fetch_day(self.watch, self.spec.departure_date, transport=lambda url, timeout: html, timeout=5)
        verdict = screen(points, (self.spec.origins[0], self.spec.destination), FareGuard())
        _itineraries, _filtered, unverified = _extract_itineraries(
            list(verdict.accepted), self.spec, self.watch)
        return unverified


class ReturnLegVerifyTests(unittest.TestCase):
    def test_unverifiable_return_is_rejected_with_warning_input(self):
        # The live round-trip initial query shape: outbound-selection records
        # only, no return legs anywhere. Every price must be filtered out.
        out, _ = _roundtrip_legs()
        html = _html_payload([_itinerary_record(out, 4166)])
        itineraries, filtered = _FetchHarness(html).run()
        self.assertEqual(itineraries, [], "unverifiable return is never bookable")
        self.assertEqual(len(filtered), 1)
        self.assertIn("return leg not present", filtered[0].reason)

    def test_missing_return_date_on_first_leg_is_rejected(self):
        # A return leg with endpoints and clocks but no [YYYY, MM, DD] array:
        # the return date cannot be proven, so the price must be rejected,
        # never presented as bookable.
        out, _ = _roundtrip_legs()
        ret_leg, _ = _leg("SFO", "FRA", (2027, 1, 8), (14, 0), (8, 5), 605, "LH", "401")
        stripped = [x for x in ret_leg if not (
            isinstance(x, list) and len(x) == 3
            and all(isinstance(v, int) and not isinstance(v, bool) for v in x)
        )]  # remove the [YYYY, MM, DD] arrays: the leg carries clocks but no date
        html = _html_payload([_itinerary_record(out + [(stripped, [])], 4166)])
        itineraries, filtered = _FetchHarness(html).run()
        self.assertEqual(itineraries, [], "an undated return leg is never bookable")
        self.assertEqual(len(filtered), 1)
        self.assertIn("carries no date", filtered[0].reason)

    def test_counting_path_excludes_spec_violation_but_includes_unverifiable(self):
        out, _ = _roundtrip_legs()
        # A return that violates the spec (wrong date) exists but is
        # verifiable: it must NOT count as lacking return verification.
        wrong_day = _leg("SFO", "FRA", (2027, 1, 9), (14, 0), (8, 5), 605, "LH", "401")
        harness = _FetchHarness(_html_payload([_itinerary_record(out + [wrong_day], 4166)]))
        self.assertEqual(harness._counting_run(harness.html), 0)

        # An unverifiable return (absent legs) DOES count.
        html_absent = _html_payload([_itinerary_record(out, 4166)])
        self.assertEqual(harness._counting_run(html_absent), 1)

        # An unparseable record: no fabricated flight numbers in the filter
        # line, an honest reason, and counted as lacking return verification.
        # A record shaped enough to parse as a priced itinerary but whose
        # legs cannot be re-parsed: no fabricated flight numbers in the
        # filter line, an honest reason, and counted as lacking return
        # verification.
        pair = [[None, 4166], "tok9"]
        junk = [
            "multi", [], None, "FRA", "FRA Airport", "SFO Airport", "SFO",
            None, None, None, None, None, None, None, None, None,
            None, None, None, None, None, None,
            None, None, None,
            pair,
        ]
        html_junk = _html_payload([[junk, pair]])
        itineraries, filtered = _FetchHarness(html_junk).run()
        self.assertEqual(itineraries, [])
        self.assertEqual(len(filtered), 1)
        self.assertIn("return leg not present", filtered[0].reason)
        self.assertNotIn("XX", filtered[0].description)
        self.assertEqual(harness._counting_run(html_junk), 1)

    def test_outbound_only_1stop_record_reaches_verification_with_honest_return_date(self):
        # The live round-trip initial-query shape: a 1-stop outbound record
        # (FRA-LIS-SFO) with no return legs. The fetch layer must NOT echo
        # the last leg's date as the return date; the price must survive
        # fetch_day and be rejected by the return-leg verification instead.
        out = [
            _leg("FRA", "LIS", (2026, 12, 31), (10, 0), (12, 20), 140, "LH", "400"),
            _leg("LIS", "SFO", (2026, 12, 31), (14, 40), (18, 40), 400, "LH", "401"),
        ]
        html = _html_payload([_itinerary_record(out, 4166)])
        harness = _FetchHarness(html)
        points = fetch_day(harness.watch, harness.spec.departure_date,
                           transport=harness.transport, timeout=5)
        self.assertEqual(len(points), 1,
                         "a 1-stop outbound fare must not be dropped by the min-stay check")
        self.assertEqual(points[0].return_date, "",
                         "an outbound-only record has no return date to report")
        itineraries, filtered = _FetchHarness(html).run()
        self.assertEqual(itineraries, [])
        self.assertEqual(len(filtered), 1)
        self.assertIn("return leg not present", filtered[0].reason)
        self.assertEqual(harness._counting_run(html), 1)

    def test_return_with_4h_stopover_is_rejected(self):
        out, ret = _roundtrip_legs(ret_stopover_min=240)
        html = _html_payload([_itinerary_record(out + ret, 3595)])
        itineraries, filtered = _FetchHarness(html).run()
        self.assertEqual(itineraries, [])
        self.assertEqual(len(filtered), 1)
        self.assertIn("return layover 240 min exceeds max 180 min", filtered[0].reason)

    def test_return_with_2h_stopover_is_accepted_with_both_legs(self):
        out, ret = _roundtrip_legs(ret_stopover_min=120)
        html = _html_payload([_itinerary_record(out + ret, 3595)])
        itineraries, filtered = _FetchHarness(html).run()
        self.assertEqual(filtered, [])
        self.assertEqual(len(itineraries), 1)
        it = itineraries[0]
        # Outbound leg surfaced...
        self.assertEqual(it.marketing_flight_numbers.split(" out,")[0], "LH 400")
        self.assertEqual(it.stop_city, "DIRECT")
        # ...and the return leg: flight numbers, stop city, and layover.
        self.assertEqual(it.return_flight_numbers, "TP 652/LH 1040")
        self.assertEqual(it.return_stop_city, "LIS")
        self.assertEqual(it.return_layover_minutes, 120)
        self.assertEqual(it.return_stops, 1)
        self.assertIn("return", it.marketing_flight_numbers)

    def test_return_on_wrong_date_is_rejected(self):
        out, ret = _roundtrip_legs()
        wrong_day = _leg("SFO", "FRA", (2027, 1, 9), (14, 0), (8, 5), 605, "LH", "401")
        html = _html_payload([_itinerary_record(out + [wrong_day], 4166)])
        itineraries, filtered = _FetchHarness(html).run()
        self.assertEqual(itineraries, [])
        self.assertEqual(len(filtered), 1)
        self.assertIn("2027-01-09", filtered[0].reason)
        self.assertIn("2027-01-08", filtered[0].reason)

    def test_outbound_long_layover_still_rejected(self):
        # Outbound FRA->JFK->SFO with a 200-min connection, clean return.
        out = [
            _leg("FRA", "JFK", (2026, 12, 31), (10, 0), (12, 20), 500, "DE", "2016"),
            _leg("JFK", "SFO", (2026, 12, 31), (15, 40), (19, 0), 400, "AA", "15"),
        ]
        _, ret = _roundtrip_legs()
        html = _html_payload([_itinerary_record(out + ret, 3210)])
        itineraries, filtered = _FetchHarness(html).run()
        self.assertEqual(itineraries, [])
        self.assertEqual(len(filtered), 1)
        self.assertIn("outbound layover 200 min exceeds max 180 min", filtered[0].reason)

    def test_report_renders_warning_and_filtered_section(self):
        out, _ = _roundtrip_legs()
        html = _html_payload([_itinerary_record(out, 4166)])
        harness = _FetchHarness(html)
        itineraries, filtered = harness.run()
        report = RecrawlReport(
            spec=harness.spec,
            run_date="2026-12-01",
            timestamp="2026-12-01T12:00:00+00:00",
            itineraries=itineraries,
            no_fares_origins=[],
            errors=[],
            filtered=filtered,
            warnings=[
                "1 round-trip price(s) lacked return-leg verification and were "
                "filtered out, not presented as bookable."
            ],
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            path = report.write_report_md(Path(tmpdir))
            content = path.read_text()
            self.assertIn("## Warnings", content)
            self.assertIn("lacked return-leg verification", content)
            self.assertIn("## Filtered-out itineraries", content)
            self.assertIn("return leg not present", content)

    def test_report_table_shows_both_legs(self):
        # Return layover exactly at the 180-min cap: accepted, and the table
        # must surface both legs' flight numbers plus the return layover.
        out, ret = _roundtrip_legs(ret_stopover_min=180)
        html = _html_payload([_itinerary_record(out + ret, 3595)])
        harness = _FetchHarness(html)
        itineraries, filtered = harness.run()
        report = RecrawlReport(
            spec=harness.spec,
            run_date="2026-12-01",
            timestamp="2026-12-01T12:00:00+00:00",
            itineraries=itineraries,
            no_fares_origins=[],
            errors=[],
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            path = report.write_report_md(Path(tmpdir))
            content = path.read_text()
            self.assertIn("LH 400", content)            # outbound flight number
            self.assertIn("TP 652/LH 1040", content)    # return flight numbers
            self.assertIn("SFO → LIS → FRA", content)   # return routing
            self.assertIn("3h 00m", content)            # return layover


class PriceHistoryKeyStabilityTests(unittest.TestCase):
    """The price-history key stays stable across days when both legs show."""

    def setUp(self):
        self.out_dir = Path(tempfile.mkdtemp())
        self.spec = RecrawlSpec(
            origins=["FRA"],
            destination="SFO",
            departure_date="2026-12-31",
            return_date="2027-01-08",
            cabin="business",
            currency="EUR",
            max_stops=1,
            max_layover_min=180,
            passengers=3,
            out_dir=str(self.out_dir),
        )

    def tearDown(self):
        import shutil
        shutil.rmtree(self.out_dir, ignore_errors=True)

    def test_key_stable_across_days(self):
        out, ret = _roundtrip_legs(ret_stopover_min=120)
        html = _html_payload([_itinerary_record(out + ret, 3595)])
        harness = _FetchHarness(html)
        itineraries, _ = harness.run()
        self.assertEqual(len(itineraries), 1)

        keys = []
        for day, price_cents in (("2026-12-01", 359500), ("2026-12-02", 340000)):
            it = Itinerary(**{**itineraries[0].__dict__, "per_ticket_price_cents": price_cents})
            keys.append(it.key())
            report = RecrawlReport(
                spec=self.spec,
                run_date=day,
                timestamp=f"{day}T12:00:00+00:00",
                itineraries=[it],
                no_fares_origins=[],
                errors=[],
            )
            _write_report_json(report, self.out_dir)

        self.assertEqual(keys[0], keys[1], "the key must not change across days")

        reports = _load_all_reports(self.out_dir)
        entries = _build_price_history(reports, self.spec)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry.prices["2026-12-01"], 359500)
        self.assertEqual(entry.prices["2026-12-02"], 340000)
        # The key covers outbound stop + flight numbers incl. the return leg.
        self.assertEqual(entry.key[0], "FRA")
        self.assertIn("LH 400", entry.key[2])
        self.assertIn("TP 652/LH 1040", entry.key[2])
        content = _write_price_history_md(entries, self.out_dir, self.spec).read_text()
        self.assertIn("LH 400", content)
        self.assertIn("TP 652/LH 1040", content)


class ReturnCandidateTests(unittest.TestCase):
    """The headless-Chromium flow's candidates complete the return leg.

    The HTTP payload carries outbound selections only (the live round-trip
    initial-query shape); the return-leg selection is completed by
    `flightwatch.return_leg` and handed to `_extract_itineraries` as
    candidates. These tests pin the contract: a candidate whose outbound side
    matches the point supplies real return legs for verification, and a point
    with no matching candidate is still filtered out with its reason.
    """

    def setUp(self):
        self.spec = RecrawlSpec(
            origins=["FRA"],
            destination="SFO",
            departure_date="2026-12-31",
            return_date="2027-01-08",
            cabin="business",
            currency="EUR",
            max_stops=1,
            max_layover_min=180,
            passengers=3,
            out_dir="/tmp/test",
        )
        self.watch = _build_watch_for_origin(self.spec, "FRA")

    def _point(self, html):
        points = fetch_day(self.watch, self.spec.departure_date,
                           transport=lambda url, timeout: html, timeout=5)
        self.assertEqual(len(points), 1)
        return points[0]

    def test_candidate_supplies_the_return_leg(self):
        # Outbound FRA->SFO nonstop in the payload, no return legs; the flow
        # yields the SFO->FRA return selection. The price must be presented
        # with the candidate's real return leg.
        out, _ = _roundtrip_legs()
        html = _html_payload([_itinerary_record(out, 4166)])
        point = self._point(html)
        ret_leg = LegInfo("SFO", "FRA", "2027-01-08", "14:00", "08:05", 605, "LH", "401")
        candidate = ReturnLegCandidate(legs=[ret_leg], price_units=4166, price_token="tok")
        itineraries, filtered, unverified = _extract_itineraries(
            [point], self.spec, self.watch, return_candidates=[candidate])
        self.assertEqual(filtered, [])
        self.assertEqual(unverified, 0)
        self.assertEqual(len(itineraries), 1)
        it = itineraries[0]
        self.assertEqual(it.return_flight_numbers, "LH 401")
        self.assertEqual(it.return_stop_city, "DIRECT")
        self.assertEqual(it.return_layover_minutes, 0)
        self.assertEqual(it.per_ticket_price_cents, 416600)

    def test_no_matching_candidate_still_filters_with_reason(self):
        # The flow completed but yielded no candidate for this point (e.g.
        # the point's outbound is 1-stop while the candidate is a nonstop
        # return selection): the price must be filtered out, never estimated.
        out, _ = _roundtrip_legs()
        html = _html_payload([_itinerary_record(out, 4166)])
        point = self._point(html)
        ret_leg = LegInfo("SFO", "FRA", "2027-01-08", "14:00", "08:05", 605, "LH", "401")
        candidate = ReturnLegCandidate(legs=[ret_leg], price_units=4166, price_token="tok")
        # A 1-stop candidate against a nonstop point: no match.
        stop_ret = [
            LegInfo("SFO", "LIS", "2027-01-08", "14:00", "22:45", 525, "TP", "652"),
            LegInfo("LIS", "FRA", "2027-01-09", "00:45", "08:20", 455, "LH", "1040"),
        ]
        mismatched = ReturnLegCandidate(legs=stop_ret, price_units=4166, price_token="tok")
        itineraries, filtered, unverified = _extract_itineraries(
            [point], self.spec, self.watch, return_candidates=[mismatched])
        self.assertEqual(itineraries, [])
        self.assertEqual(unverified, 1)
        self.assertEqual(len(filtered), 1)
        self.assertIn("return leg not present", filtered[0].reason)

    def test_candidate_return_violating_spec_is_still_rejected(self):
        # A candidate whose return leg violates the spec (wrong date) must be
        # rejected exactly like a payload return leg - the flow does not
        # bypass verification.
        out, _ = _roundtrip_legs()
        html = _html_payload([_itinerary_record(out, 4166)])
        point = self._point(html)
        wrong_day = LegInfo("SFO", "FRA", "2027-01-09", "14:00", "08:05", 605, "LH", "401")
        candidate = ReturnLegCandidate(legs=[wrong_day], price_units=4166, price_token="tok")
        itineraries, filtered, unverified = _extract_itineraries(
            [point], self.spec, self.watch, return_candidates=[candidate])
        self.assertEqual(itineraries, [])
        self.assertEqual(unverified, 0, "a spec-violating return exists and is verifiable")
        self.assertEqual(len(filtered), 1)
        self.assertIn("2027-01-09", filtered[0].reason)

    def test_candidate_with_bad_layover_is_rejected(self):
        # The candidate's return leg carries an uncomputable layover (the
        # first leg's arrival time is missing): rejected with that reason,
        # never estimated. The legs still parse (endpoints + clocks), so the
        # candidate survives parsing and the layover check rejects it.
        out, _ = _roundtrip_legs()
        html = _html_payload([_itinerary_record(out, 4166)])
        point = self._point(html)
        # A 1-stop return whose first leg has no arrival time: the connection
        # at LIS cannot be computed, so the return is unverifiable.
        bad_return = [
            LegInfo("SFO", "LIS", "2027-01-08", "14:00", "", 525, "TP", "652"),
            LegInfo("LIS", "FRA", "2027-01-08", "22:00", "08:20", 455, "LH", "1040"),
        ]
        candidate = ReturnLegCandidate(legs=bad_return, price_units=4166, price_token="tok")
        # The point is a nonstop outbound; the candidate is a 1-stop return.
        # Matching is by stop count, so build a matching 1-stop candidate by
        # using the same stop count the matcher compares: the point's.
        itineraries, filtered, unverified = _extract_itineraries(
            [point], self.spec, self.watch, return_candidates=[candidate])
        self.assertEqual(itineraries, [])
        self.assertEqual(len(filtered), 1)
        self.assertIn("return leg not present", filtered[0].reason,
                      "a 1-stop candidate never matches a nonstop point")

    def test_candidate_1stop_point_with_uncomputable_return_layover(self):
        # A 1-stop outbound point paired with a 1-stop return candidate whose
        # connection cannot be computed: rejected with the layover reason.
        out = [
            _leg("FRA", "LIS", (2026, 12, 31), (10, 0), (12, 20), 140, "LH", "400"),
            _leg("LIS", "SFO", (2026, 12, 31), (14, 40), (18, 40), 400, "LH", "401"),
        ]
        html = _html_payload([_itinerary_record(out, 4166)])
        point = self._point(html)
        self.assertEqual(point.stop_count, 1)
        bad_return = [
            LegInfo("SFO", "LIS", "2027-01-08", "14:00", "", 525, "TP", "652"),
            LegInfo("LIS", "FRA", "2027-01-08", "22:00", "08:20", 455, "LH", "1040"),
        ]
        candidate = ReturnLegCandidate(legs=bad_return, price_units=4166, price_token="tok")
        itineraries, filtered, unverified = _extract_itineraries(
            [point], self.spec, self.watch, return_candidates=[candidate])
        self.assertEqual(itineraries, [])
        self.assertEqual(len(filtered), 1)
        self.assertIn("return layover cannot be computed", filtered[0].reason)


class LayoverHelperTests(unittest.TestCase):
    def test_single_leg_is_zero(self):
        legs = [LegInfo("SFO", "FRA", "2027-01-08", "14:00", "08:05", 605, "LH", "401")]
        self.assertEqual(layover_minutes_between_legs(legs), 0)

    def test_two_legs_exact_connection(self):
        legs = [
            LegInfo("SFO", "LIS", "2027-01-08", "14:00", "22:45", 525, "TP", "652"),
            LegInfo("LIS", "FRA", "2027-01-09", "00:45", "08:20", 455, "LH", "1040"),
        ]
        self.assertEqual(layover_minutes_between_legs(legs), 120)

    def test_missing_arrival_is_none_not_estimate(self):
        legs = [
            LegInfo("SFO", "LIS", "2027-01-08", "", "", 525, "TP", "652"),
            LegInfo("LIS", "FRA", "2027-01-09", "00:45", "08:20", 455, "LH", "1040"),
        ]
        self.assertIsNone(layover_minutes_between_legs(legs))


if __name__ == "__main__":
    unittest.main(verbosity=2)
