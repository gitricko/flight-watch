"""Return-leg completion: the second page step that makes a round-trip price
verifiable.

Google Flights' round-trip HTTP query answers with outbound-selection
itineraries only - the return-leg selection lives behind a second page
interaction. This module performs that interaction in a browser, defaulted
to the Obscura stealth transport (`flightwatch.obscura`, CDP over
`connect_over_cdp`) with plain headless Chromium kept as the documented
fallback:

1. Load the same `q=` round-trip search in the browser (Obscura by default).
2. Activate the first outbound result (keyboard activation: the results list
   sits under an overlay that intercepts pointer clicks).
3. Wait for the return-selection step the SPA performs client-side. The
   selection is served by the page's own `FlightsFrontendService/
   GetShoppingResults` batchexecute call; the flow captures that response
   through the browser's own network layer and parses it with the fetch
   layer's leg helpers.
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
import os
import random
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
from .obscura import (
    CHROMIUM,
    OBSCURA,
    connect_obscura_over_cdp,
    cdp_endpoint_reachable,
    handle_consent_interstitial,
    is_bot_check_page,
    resolve_transport,
)

# How long the browser flow may take in total, per origin. The proxy latency
# behind a residential endpoint stretches every step (initial render ~15s,
# the return-selection response ~6s after activation on a clean run), and the
# flow now retries through transient throttles, so the default budget is
# generous; `--flow-timeout` still caps it per run.
DEFAULT_FLOW_TIMEOUT_SECONDS = 240.0
# Poll interval while waiting for the return-selection step to render.
_POLL_SECONDS = 0.5
# Per-render wait for the outbound results list to appear. A residential
# proxy needs well over the 30s the pre-proxy code allowed; the budget is
# min(this, the flow deadline) so a short deadline still fails fast.
RESULTS_RENDER_WAIT_SECONDS = 90.0
# Grace window after activation for the return-selection response to arrive
# and be parsed, independent of how much of the overall budget is left.
RETURN_CAPTURE_GRACE_SECONDS = 60.0
# Back-off before retrying a flow attempt after a throttle (bot-check page).
THROTTLE_BACKOFF_MIN_SECONDS = 5.0
THROTTLE_BACKOFF_JITTER_SECONDS = 5.0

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


class ReturnThrottledError(ReturnFlowError):
    """The flow could not complete because Google kept serving bot-check pages.

    A retryable throttle, not a code failure: the caller reports it as such
    and the fares stay filtered with a concrete reason. Raised only after the
    retry budget inside `complete_return_selection` is exhausted.
    """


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
    """Launch headless Chromium, trying the bundled browser then the system one.

    When neither browser exists the failure is a ReturnFlowError like any
    other un-runnable flow - never a bare crash the caller cannot classify.
    """
    args = ["--no-sandbox", "--disable-dev-shm-usage"]
    try:
        return pw.chromium.launch(headless=True, args=args)
    except Exception:
        try:
            return pw.chromium.launch(headless=True, args=args, executable_path="/usr/bin/chromium")
        except Exception as exc:
            raise ReturnFlowError(
                f"no usable Chromium browser in this environment: {exc}"
            ) from exc


def _open_obscura_browser(pw):
    """Connect to the local Obscura CDP endpoint, or raise FetchError."""
    return connect_obscura_over_cdp(pw)


def _open_cdp_page(browser, capture: list[str], progress=None):
    """A page on the CDP connection, with the service-response capture wired.

    Obscura serves its own CDP sessions, and Playwright's `response.text()`
    over `connect_over_cdp` cannot always read a cross-process batchexecute
    body, so the capture goes straight to CDP: a `Network.enable` session
    reads `FlightsFrontendService` response bodies with
    `Network.getResponseBody`. The parse is the same as the
    Playwright-launched Chromium path.
    """
    try:
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = context.new_page()
    except Exception:
        # Some CDP endpoints expose only the launch context.
        page = browser.new_page()

    try:
        cdp = page.context.new_cdp_session(page)
        cdp.send("Network.enable")
    except Exception:
        cdp = None

    if cdp is not None:
        def on_cdp_event(event):
            if event.get("method") != "Network.responseReceived":
                return
            params = event.get("params") or {}
            url = (params.get("response") or {}).get("url", "")
            if "FlightsFrontendService" not in url:
                return
            try:
                body = cdp.send("Network.getResponseBody",
                                {"requestId": params.get("requestId", "")})
            except Exception:
                return
            text = body.get("body", "") if isinstance(body, dict) else ""
            if body and body.get("base64Encoded"):
                import base64
                try:
                    text = base64.b64decode(text).decode("utf-8", errors="replace")
                except Exception:
                    text = ""
            if text and len(text) > 200:
                capture.append(text)

        cdp.on("event", on_cdp_event)
        return page

    # Fallback: Playwright's own response events (works on a launched
    # Chromium; may miss bodies over some CDP endpoints).
    def on_response(resp):
        if "FlightsFrontendService" not in resp.url:
            return
        try:
            body = _cdp_response_body(page, resp)
        except Exception:
            return
        if body and len(body) > 200:
            capture.append(body)
        elif progress:
            progress(
                "a FlightsFrontendService response was seen but its body "
                "could not be read over CDP"
            )

    page.on("response", on_response)
    return page


def _cdp_response_body(page, resp):
    """The body of a captured response.

    Obscura serves a standard CDP endpoint; the response event carries the
    URL and Playwright can read the body through the CDP connection. When
    the body cannot be read the capture simply misses that response - the
    wait-for-candidate loop then reloads and retries, never guessing.
    """
    try:
        return resp.text()
    except Exception:
        return ""


class _Throttled(Exception):
    """Internal: a retryable throttle (bot-check page) hit mid-attempt.

    The attempt loop in `complete_return_selection` catches this, backs off
    briefly, and retries the selection instead of failing the whole origin -
    the front-door fetch layer proved a retry clears transient throttles.
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def complete_return_selection(
    url: str,
    destination: str,
    origin: str,
    timeout: float = DEFAULT_FLOW_TIMEOUT_SECONDS,
    browser_factory: Callable[..., Any] | None = None,
    progress: Callable[[str], None] | None = None,
    transport: str | None = None,
) -> list[ReturnLegCandidate]:
    """Run the return-leg selection flow and return its candidates.

    `url` is the Google Flights `q=` search URL for the round trip. Returns
    the parsed return-leg candidates; an empty list means the flow completed
    but carried no verifiable return selection (the caller must then filter
    the itinerary out). A flow that cannot run at all (no browser, dead page,
    persistent consent wall, or a throttle that survives the whole retry
    budget) raises ReturnFlowError.

    The browser transport defaults to Obscura (CDP over
    `connect_over_cdp`); when its endpoint is unreachable the flow falls back
    to plain headless Chromium with a clear log line. An explicit `transport`
    (or FLIGHTWATCH_TRANSPORT) picks one; FLIGHTWATCH_FLOW_TRANSPORT=chromium
    forces the fallback path.

    Behind a residential proxy every step is slower (initial render ~15s,
    the return-selection response ~6s after activation on a clean run) and
    Google answers with transient bot-check pages often, so the flow runs as
    a loop of full attempts: each attempt reloads the search, waits for the
    outbound results with a proxy-sized budget, activates the first one, and
    waits for the return-selection response. A bot-check page mid-flow backs
    off briefly and retries rather than failing the origin; the budget for
    all attempts is `timeout`.
    """
    try:
        from playwright import sync_api as _sync_api
    except ImportError as exc:
        raise ReturnFlowError(
            "playwright is not installed; the return-leg selection cannot be "
            "completed in this environment"
        ) from exc
    sync_playwright = _sync_api.sync_playwright

    captured: list[str] = []
    deadline = time.monotonic() + timeout

    with sync_playwright() as pw:
        if browser_factory is not None:
            browser = browser_factory(pw)
            page = _new_context_page(browser, captured)
        else:
            chosen = resolve_transport(
                transport if transport is not None else os.environ.get("FLIGHTWATCH_FLOW_TRANSPORT")
            )
            browser = None
            page = None
            if chosen == OBSCURA and cdp_endpoint_reachable():
                try:
                    browser = _open_obscura_browser(pw)
                    page = _open_cdp_page(browser, captured, progress)
                except FetchError as exc:
                    print(
                        f"flightwatch.return_leg: Obscura flow unavailable ({exc}); "
                        "falling back to plain chromium",
                        file=sys.stderr,
                    )
                    browser = None
                    page = None
            if page is None:
                browser = _launch_browser(pw)
                page = _new_context_page(browser, captured)
        try:
            return _run_attempt_loop(
                page, url, destination, origin, captured, deadline, progress,
            )
        finally:
            try:
                browser.close()
            except Exception:
                pass


def _run_attempt_loop(
    page,
    url: str,
    destination: str,
    origin: str,
    captured: list[str],
    deadline: float,
    progress: Callable[[str], None] | None,
) -> list[ReturnLegCandidate]:
    """Full selection attempts until candidates arrive, the budget runs out,
    or a hard failure (consent wall, dead page) ends the flow.

    One attempt is one load-activate-capture cycle (`_run_selection_attempt`);
    a throttled or no-response attempt backs off briefly and retries while the
    budget allows. When the budget is exhausted with a throttle seen, the flow
    reports the retryable throttle (ReturnThrottledError); otherwise it keeps
    the historical "could not complete the outbound selection" failure.
    """
    last_reason = "the results never rendered"
    saw_throttle = False
    attempts = 0
    while time.monotonic() < deadline:
        attempts += 1
        attempt_deadline = min(deadline, time.monotonic() + RESULTS_RENDER_WAIT_SECONDS + RETURN_CAPTURE_GRACE_SECONDS)
        try:
            result = _run_selection_attempt(
                page, url, destination, origin, captured, attempt_deadline, progress,
            )
        except _Throttled as exc:
            saw_throttle = True
            last_reason = f"Google served a bot-check page ({exc.reason})"
            if progress:
                progress(f"throttled mid-flow ({exc.reason}); backing off and retrying")
            if not _backoff(deadline, THROTTLE_BACKOFF_MIN_SECONDS):
                break
            continue
        except _NoResults as exc:
            last_reason = f"the results never rendered ({exc.reason})"
            if progress:
                progress(f"outbound results never rendered; retrying the attempt")
            if not _backoff(deadline, 2.0):
                break
            continue
        if result is not None:
            return result
        # The attempt ran its course without a return-selection response.
        last_reason = "the return-selection response never arrived"
        if attempts >= 2:
            # A second full attempt with no response means Google served the
            # return list rendered-only (or nothing): report what was
            # captured rather than retrying forever - an empty candidate list,
            # never a guess.
            if progress:
                progress("return-selection response did not carry a parsable return leg")
            return []
        if not _backoff(deadline, 2.0):
            break
    if saw_throttle:
        raise ReturnThrottledError(
            f"could not complete the return-selection flow: {last_reason} "
            "(retried through the whole budget)"
        )
    raise ReturnFlowError(f"could not complete the outbound selection: {last_reason}")


def _backoff(deadline: float, seconds: float) -> bool:
    """Sleep up to `seconds` (plus jitter); False when the budget is spent."""
    nap = seconds + random.uniform(0, min(seconds, THROTTLE_BACKOFF_JITTER_SECONDS))
    if time.monotonic() + nap >= deadline:
        return False
    time.sleep(nap)
    return True


def _goto_timeout_ms(deadline: float) -> int:
    """Goto timeout in ms, clamped to the time remaining in `deadline`."""
    remaining = deadline - time.monotonic()
    return max(min(60000, int(max(remaining, 0.0) * 1000)), 1000)


def _run_selection_attempt(
    page,
    url: str,
    destination: str,
    origin: str,
    captured: list[str],
    deadline: float,
    progress: Callable[[str], None] | None,
) -> list[ReturnLegCandidate] | None:
    """One load-activate-capture attempt.

    Returns the parsed candidates when the return-selection response arrived
    and carried parsable return legs; None when the attempt ran its course
    without one (retryable); raises `_Throttled` on a bot-check page (the
    caller retries after a back-off) and `FetchError` on a persistent consent
    wall or an un-runnable page (hard flow failures).
    """
    # The initial load is retryable network slowness, not a hard failure:
    # a timeout or connection error here converts to _NoResults so the
    # caller backs off and retries the attempt (the reload inside the render
    # loop is already handled the same way); an unclassified Playwright
    # error must never escape and crash the whole recrawl run.
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=_goto_timeout_ms(deadline))
    except FetchError:
        raise
    except Exception as exc:
        raise _NoResults(f"the search load failed: {exc}") from exc

    # A bot-check answer (google.com/sorry/...) is a throttle, never results:
    # let the caller back off and retry the whole attempt.
    if is_bot_check_page(page):
        raise _Throttled(f"bot-check page on load ({page.url[:120]})")

    # The consent interstitial is handled explicitly: a persistent wall is a
    # flow failure, never empty results.
    _handle_consent(page, deadline)

    # Wait for the outbound results to render. The row sits under an overlay
    # that intercepts pointer clicks, so it is focused and activated with the
    # keyboard. The first answer is sometimes a transient empty/bot-check
    # render and the results list can re-render (and briefly lose its rows)
    # between the count check and the activation, so the whole wait runs in a
    # loop: a throttle or a dead render reloads the search and retries while
    # the attempt's budget allows. Google sometimes answers with an sgsync
    # redirect (a sync hop that bounces back to the search) instead of the
    # results; that hop is waited out, never navigated back through.
    activated = False
    last_reason = "the results never rendered"
    render_deadline = min(deadline, time.monotonic() + RESULTS_RENDER_WAIT_SECONDS)
    while time.monotonic() < render_deadline and not activated:
        try:
            if "sgsync" in page.url:
                _settle_sgsync(page, url, min(render_deadline, time.monotonic() + 30.0))
            if not _wait_for(page, lambda: page.locator(_SELECT_SELECTOR).count() > 0,
                             min(time.monotonic() + 15.0, render_deadline)):
                if is_bot_check_page(page):
                    last_reason = f"bot-check page while waiting for results ({page.url[:120]})"
                else:
                    # A consent wall that appeared is handled, not mistaken
                    # for empty results.
                    _handle_consent(page, min(deadline, time.monotonic() + 15.0))
                if time.monotonic() >= render_deadline:
                    break
                # Reload the search (never go back into the history the
                # throttle bounced through) and keep waiting.
                page.goto(url, wait_until="domcontentloaded", timeout=_goto_timeout_ms(deadline))
                continue
            time.sleep(2)
            page.locator(_SELECT_SELECTOR).first.focus(timeout=10000)
            page.keyboard.press("Enter")
            activated = True
        except _Throttled:
            raise
        except FetchError:
            raise
        except Exception as exc:
            last_reason = str(exc)
            time.sleep(1)
    if not activated:
        # A bot-check page at the end of the render wait is the retryable
        # throttle; anything else is the attempt's honest "never rendered".
        if is_bot_check_page(page):
            raise _Throttled(last_reason)
        raise _NoResults(last_reason)

    # The SPA then fetches the return selection via its own service call; the
    # capture was armed on the CDP session before this click. Wait for a
    # candidate-bearing response, watching for a throttle mid-wait. Over the
    # proxy the response can be slow: the wait is its own proxy-sized window,
    # independent of the render budget the attempt started with.
    capture_deadline = min(deadline, time.monotonic() + RETURN_CAPTURE_GRACE_SECONDS)
    while time.monotonic() < capture_deadline:
        if _has_return_candidate(captured, destination, origin):
            candidates: list[ReturnLegCandidate] = []
            for body in captured:
                candidates.extend(parse_return_candidates(body, destination, origin))
            return candidates
        if is_bot_check_page(page):
            raise _Throttled(f"bot-check page during the return-selection wait ({page.url[:120]})")
        time.sleep(_POLL_SECONDS)
    if progress:
        progress(
            f"no parsable return-selection response within the capture window "
            f"({len(captured)} FlightsFrontendService response(s) captured)"
        )
    # No parsable response within the grace window: retryable, not fatal.
    return None


class _NoResults(Exception):
    """Internal: the outbound results never rendered in this attempt.

    Retryable like a throttle but without the bot-check semantics; the
    caller simply retries the attempt (a fresh load), and the historical
    'could not complete the outbound selection' failure surfaces when the
    whole budget runs out.
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _new_context_page(browser, captured: list[str]):
    """A fresh browser context + page with the service-response capture wired."""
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
    return page


def _handle_consent(page, deadline: float) -> None:
    """Run consent handling with a budget tied to the flow deadline.

    The consent dialog renders a few seconds after DOMContentLoaded (and
    after a redirect chain that can eat most of a short timeout), so the
    budget is the flow's remaining time, capped - a wall that never clears
    still fails within the cap.
    """
    budget = min(30.0, max(5.0, deadline - time.monotonic()))
    handle_consent_interstitial(page, timeout=budget)


def _settle_sgsync(page, url: str, deadline: float) -> None:
    """Wait out Google's sgsync sync redirect, reloading once if needed.

    The sync hop lands on a google.com/sgsync URL that bounces back to the
    search on its own; waiting for the bounce is what lets the results
    render. When the bounce stalls, one reload of the original search URL
    gets through. (Reloading, not going back: history can hold the
    bot-check page the throttle bounced through, and navigating back to it
    is what turned one transient throttle into a dead flow.)
    """
    try:
        if "sgsync" not in page.url:
            return
        _wait_for(page, lambda: "sgsync" not in page.url, deadline)
        if "sgsync" in page.url:
            page.goto(url, wait_until="domcontentloaded", timeout=_goto_timeout_ms(deadline))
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