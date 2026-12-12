"""Return-leg completion: the second page step that makes a round-trip price
verifiable.

Google Flights' round-trip HTTP query answers with outbound-selection
itineraries only - the return-leg selection lives behind a second page
interaction (decision D1's headless-Chromium fallback). This module performs
that interaction:

1. Load the same `q=` round-trip search in headless Chromium.
2. Activate the first outbound result (keyboard activation: the results list
   sits under an overlay that intercepts pointer clicks).
3. Wait for the return-selection step the SPA performs client-side. The
   selection is served by the page's own `FlightsFrontendService/
   GetShoppingResults` batchexecute call; the transport captures that
   response and parses it with the fetch layer's leg helpers.
4. Return the verified return-leg records (`ReturnLegCandidate`s), or an
   empty list when the flow cannot be completed.

Everything here is evidence-gathering: a candidate carries the payload's own
leg arrays and price token, and the caller (recrawl) still runs the
verify-or-reject checks against the spec. Nothing is synthesized or
estimated; a flow that cannot be completed yields no candidate, and the
itinerary is filtered out with its reason.

The module imports Playwright lazily, so the package keeps working (and the
offline test suite keeps running) in environments without it; a missing
Playwright is reported as "no return candidate", never as a failure that
relaxes the contract.
"""

from __future__ import annotations

import json
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .fetch import (
    DEFAULT_TIMEOUT_SECONDS,
    FetchError,
    LegInfo,
    _itinerary_legs,
    _leg_info,
)

# How long the browser flow may take in total, per origin.
DEFAULT_FLOW_TIMEOUT_SECONDS = 90.0
# Poll interval while waiting for the return-selection step to render.
_POLL_SECONDS = 0.5

_UA = (
    "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# The selector for a selectable flight result row. Google Flights marks every
# selectable outbound/return option with an aria-label starting "From ...";
# the label also carries the full itinerary description, which the parser
# cross-checks against the structured payload.
_SELECT_SELECTOR = '[aria-label*="Select flight"]'


@dataclass
class ReturnLegCandidate:
    """One return-leg selection candidate from the completed browser flow.

    `legs` are the payload's own LegInfo objects (real flight numbers,
    carriers, clocks, dates); `price_units` is the round-trip total Google
    quotes for this combination, in whole currency units - the same unit the
    fetch layer's `_to_cents` converts. `price_token` is the payload's opaque
    selection token, kept so the caller can correlate the candidate with the
    outbound price pair it was matched against.
    """

    legs: list[LegInfo]
    price_units: int
    price_token: str = ""
    airlines: list[str] = field(default_factory=list)

    def stop_count(self) -> int:
        return max(0, len(self.legs) - 1)


class ReturnFlowError(FetchError):
    """The browser flow could not be completed (browser missing, page dead)."""


# --- batchexecute response parsing -------------------------------------------


def _decode_batchexecute(body: str) -> list[Any]:
    """Parse a batchexecute response body into its JSON payload objects.

    The body is a `)]}'` anti-XSSI header followed by length-prefixed JSON
    lines. Returns the parsed payloads; an empty list when the body carries
    none.
    """
    payloads: list[Any] = []
    lines = body.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.isdigit():
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines):
                try:
                    payloads.append(json.loads(lines[j]))
                except ValueError:
                    pass
            i = j + 1
        else:
            i += 1
    return payloads


def _is_selection_record(node: Any) -> bool:
    """True when node is a self-contained selection record.

    The record is a 10-element list: slot 0 holds the 30-element itinerary
    record (its slot 2 is the legs list) and slot 1 is the price pair
    `[[null, price], token]`. Shape-based like the fetch layer's `_walk`, so
    Google reordering unrelated fields cannot shift the parse.
    """
    if not (isinstance(node, list) and len(node) >= 2):
        return False
    rec0 = node[0]
    if not (isinstance(rec0, list) and len(rec0) >= 3 and isinstance(rec0[2], list)):
        return False
    pair = node[1]
    return (
        isinstance(pair, list)
        and len(pair) == 2
        and isinstance(pair[0], list)
        and len(pair[0]) == 2
        and pair[0][0] is None
        and isinstance(pair[0][1], int)
        and not isinstance(pair[0][1], bool)
        and pair[0][1] > 0
    )


def _selection_records(node: Any, out: list[Any]) -> None:
    """Collect every selection record in a parsed response payload."""
    if isinstance(node, list):
        if _is_selection_record(node):
            out.append(node)
            return
        for child in node:
            _selection_records(child, out)


def parse_return_candidates(body: str, destination: str, origin: str) -> list[ReturnLegCandidate]:
    """Extract return-leg candidates from a captured service response body.

    A candidate's legs must fly destination -> origin (the return direction);
    outbound-selection records in the same response are ignored. Records
    whose legs cannot be parsed are skipped - never guessed at.
    """
    candidates: list[ReturnLegCandidate] = []
    for payload in _decode_batchexecute(body):
        for payload_item in payload if isinstance(payload, list) else []:
            if not (isinstance(payload_item, list) and payload_item and payload_item[0] == "wrb.fr"):
                continue
            inner_text = payload_item[2] if len(payload_item) > 2 else None
            if not isinstance(inner_text, str):
                continue
            try:
                inner = json.loads(inner_text)
            except ValueError:
                continue
            records: list[Any] = []
            _selection_records(inner, records)
            for rec in records:
                legs_raw = rec[0][2]
                legs: list[LegInfo] = []
                ok = True
                for leg_raw in legs_raw:
                    info = _leg_info(leg_raw)
                    if info is None:
                        ok = False
                        break
                    legs.append(info)
                if not ok or not legs:
                    continue
                # The return direction: the first leg departs FROM the
                # destination and the last arrives AT the origin.
                if legs[0].origin != destination or legs[-1].destination != origin:
                    continue
                price_pair = rec[1]
                price_units = int(price_pair[0][1])
                token = price_pair[1] if isinstance(price_pair[1], str) else ""
                airlines = rec[0][1] if isinstance(rec[0][1], list) else []
                candidates.append(ReturnLegCandidate(
                    legs=legs,
                    price_units=price_units,
                    price_token=token,
                    airlines=[a for a in airlines if isinstance(a, str)],
                ))
    return candidates


# --- the browser flow ----------------------------------------------------------


def _launch_browser(pw):
    """Launch headless Chromium, trying the bundled browser then the system one."""
    args = ["--no-sandbox", "--disable-dev-shm-usage"]
    try:
        return pw.chromium.launch(headless=True, args=args)
    except Exception:
        return pw.chromium.launch(headless=True, args=args, executable_path="/usr/bin/chromium")


def complete_return_selection(
    url: str,
    destination: str,
    origin: str,
    timeout: float = DEFAULT_FLOW_TIMEOUT_SECONDS,
    browser_factory: Callable[..., Any] | None = None,
    progress: Callable[[str], None] | None = None,
) -> list[ReturnLegCandidate]:
    """Run the return-leg selection flow and return its candidates.

    `url` is the Google Flights `q=` search URL for the round trip. Returns
    the parsed return-leg candidates; an empty list means the flow completed
    but carried no verifiable return selection (the caller must then filter
    the itinerary out). A flow that cannot run at all (no browser, dead page)
    raises ReturnFlowError.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise ReturnFlowError(
            "playwright is not installed; the return-leg selection cannot be "
            "completed in this environment"
        ) from exc

    captured: list[str] = []
    deadline = time.monotonic() + timeout

    with sync_playwright() as pw:
        if browser_factory is not None:
            browser = browser_factory(pw)
        else:
            browser = _launch_browser(pw)
        try:
            ctx = browser.new_context(
                user_agent=_UA,
                locale="en-US",
                viewport={"width": 1440, "height": 2400},
            )
            ctx.add_cookies([{"name": "SOCS", "value": "CAI", "domain": ".google.com", "path": "/"}])
            page = ctx.new_page()

            def on_response(resp):
                if "FlightsFrontendService" in resp.url:
                    try:
                        body = resp.text()
                    except Exception:
                        return
                    if body and len(body) > 200:
                        captured.append(body)

            page.on("response", on_response)
            page.goto(url, wait_until="domcontentloaded", timeout=60000)

            # Google sometimes answers with an sgsync redirect (a sync hop
            # that bounces back to the search) instead of the results; wait
            # for it to settle and reload once when it does.
            _settle_sgsync(page, deadline)

            # The consent wall sometimes appears even with the SOCS cookie.
            for btn_text in ("Accept all", "I agree"):
                try:
                    btn = page.locator(f'button:has-text("{btn_text}")').first
                    if btn.count() > 0 and btn.is_visible():
                        btn.click()
                        break
                except Exception:
                    pass

            # Wait for the outbound results to render and activate the first
            # one, as one retryable step. The first answer is sometimes a
            # transient empty/bot-check render, and the results list can
            # re-render (and briefly lose its rows) between the count check
            # and the activation, so the whole step runs in a loop: reload
            # and retry while the deadline allows. The row sits under an
            # overlay that intercepts pointer clicks, so it is focused and
            # activated with the keyboard.
            activated = False
            last_exc: str = "the results never rendered"
            while time.monotonic() < deadline and not activated:
                try:
                    if not _wait_for(page, lambda: page.locator(_SELECT_SELECTOR).count() > 0,
                                     min(time.monotonic() + 30, deadline)):
                        last_exc = "the Google Flights results never rendered"
                        page.goto(url, wait_until="domcontentloaded", timeout=60000)
                        _settle_sgsync(page, deadline)
                        continue
                    time.sleep(2)
                    page.locator(_SELECT_SELECTOR).first.focus(timeout=10000)
                    page.keyboard.press("Enter")
                    activated = True
                except Exception as exc:
                    last_exc = str(exc)
                    time.sleep(1)
            if not activated:
                raise ReturnFlowError(f"could not complete the outbound selection: {last_exc}")

            # The SPA then fetches the return selection via its own service
            # call; wait for a candidate-bearing response.
            if not _wait_for(page, lambda: _has_return_candidate(captured, destination, origin), deadline):
                # The flow may still complete without a structured candidate
                # (Google sometimes serves the return list rendered only);
                # report what was captured rather than guessing.
                if progress:
                    progress("return-selection response did not carry a parsable return leg")
                candidates: list[ReturnLegCandidate] = []
            else:
                candidates = []
                for body in captured:
                    candidates.extend(parse_return_candidates(body, destination, origin))
            return candidates
        finally:
            browser.close()


def _settle_sgsync(page, deadline: float) -> None:
    """Wait out Google's sgsync sync redirect, reloading once if needed.

    The sync hop lands on a google.com/sgsync URL that bounces back to the
    search on its own; waiting for the bounce is what lets the results
    render. When the bounce stalls, one reload of the original search URL
    gets through.
    """
    try:
        if "sgsync" not in page.url:
            return
        _wait_for(page, lambda: "sgsync" not in page.url, deadline)
        if "sgsync" in page.url:
            page.go_back(wait_until="domcontentloaded", timeout=30000)
    except Exception:
        pass


def _has_return_candidate(captured: list[str], destination: str, origin: str) -> bool:
    for body in captured:
        if parse_return_candidates(body, destination, origin):
            return True
    return False


def _wait_for(page, predicate: Callable[[], bool], deadline: float) -> bool:
    while time.monotonic() < deadline:
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(_POLL_SECONDS)
    return False