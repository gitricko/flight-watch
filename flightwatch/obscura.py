"""Obscura transport: the default browser transport for flightwatch.

Obscura (h4ckf0r0day/obscura, Apache-2.0) is a headless stealth browser that
exposes a standard CDP endpoint; Playwright drives it with
`connect_over_cdp`. The 2026-12-12 live trial (captain-approved) proved the
difference: plain Chromium was answered with Google's consent interstitial
(redirect to consent.google.com) and bot-check pages from this IP, while
Obscura v0.2.9 rendered the real Google Flights page after a consent click -
results, not walls. Install it with `tools/install-obscura.sh` (pinned to
v0.2.9); the binary is never committed.

Selection order (see `resolve_transport`):

1. `FLIGHTWATCH_TRANSPORT=http_json|chromium|obscura` wins when set - that is
   the documented fallback switch back to plain Chromium or the HTTP JSON
   path.
2. Otherwise `obscura` when its CDP endpoint is reachable (env
   `FLIGHTWATCH_OBSCURA_CDP_URL`, default http://127.0.0.1:9333).
3. Otherwise `chromium`, with a clear log line explaining the fallback.

`obscura_transport` is also a fetch-layer transport (the `q=` search URL as a
rendered page body): it connects over CDP, handles Google's consent
interstitial explicitly, and raises FetchError on a persistent interstitial
or a bot-check page - never as empty results. The return-leg flow in
`flightwatch.return_leg` uses the same CDP connection via
`connect_obscura_over_cdp`.
"""

from __future__ import annotations

import json
import os
import re as _re
import shutil
import sys
import time
import urllib.error
import urllib.request
from typing import Callable

from .fetch import DEFAULT_TIMEOUT_SECONDS, FetchError, http_transport, register_transport

# Pinned Obscura release; tools/install-obscura.sh installs exactly this.
PINNED_OBSCURA_VERSION = "0.2.9"

DEFAULT_CDP_URL = "http://127.0.0.1:9333"
DEFAULT_OBSCURA_PORT = 9333
ENV_TRANSPORT = "FLIGHTWATCH_TRANSPORT"
ENV_CDP_URL = "FLIGHTWATCH_OBSCURA_CDP_URL"
# A residential proxy endpoint (e.g. `socks5://USER:PASS@HOST:PORT`) for the
# Obscura serve invocation. FLIGHTWATCH_OBSCURA_PROXY is the flightwatch-level
# name (matching FLIGHTWATCH_OBSCURA_CDP_URL); OBSCURA_PROXY is the standalone
# name tools/install-obscura.sh has always read. The value is only ever read
# from configuration (CLI/env), never defaulted: a committed credential -
# or a committed placeholder that looks like one - would be a secret leak.
ENV_PROXY = "FLIGHTWATCH_OBSCURA_PROXY"
ENV_PROXY_INSTALLER = "OBSCURA_PROXY"

# Transport names accepted in config / env.
HTTP_JSON = "http_json"
CHROMIUM = "chromium"
OBSCURA = "obscura"

_TRANSPORT_NAMES = (HTTP_JSON, CHROMIUM, OBSCURA)

# Google's consent interstitial.
_CONSENT_HOST_MARKERS = ("consent.google.", "/url?sa=t&url=https://consent.google")
_CONSENT_BUTTONS = ("Accept all", "I agree")
# A bot-check / "unusual traffic" page: a flow failure, never empty results.
_BOT_CHECK_MARKERS = (
    "unusual traffic",
    "detected unusual traffic",
    "are you a robot",
    "/sorry/index",
)


def _log(msg: str) -> None:
    print(f"flightwatch.obscura: {msg}", file=sys.stderr)


# --- CDP endpoint -------------------------------------------------------------


def cdp_url() -> str:
    """The Obscura CDP endpoint to connect to."""
    return os.environ.get(ENV_CDP_URL, "").strip() or DEFAULT_CDP_URL


def redact_proxy(endpoint: str) -> str:
    """A display-safe form of a proxy endpoint: userinfo becomes `***`.

    `socks5://USER:PASS@HOST:PORT` -> `socks5://***@HOST:PORT`; an endpoint
    without userinfo is returned unchanged. Everything flightwatch logs or
    reports about the proxy goes through here so a credential can never land
    in a report, a log line, or a pane transcript.
    """
    return _re.sub(r"://[^/@]+@", "://***@", endpoint, count=1)


def resolve_proxy(preferred: str | None = None) -> str | None:
    """The residential-proxy endpoint for the Obscura `serve` invocation.

    An explicit `preferred` (a --proxy CLI flag) wins outright; otherwise
    FLIGHTWATCH_OBSCURA_PROXY, then the installer name OBSCURA_PROXY, are
    consulted. No value is ever defaulted: with nothing configured this
    returns None and code paths run proxy-free. A credential-carrying value
    from configuration is used as-is on the obscura command line only; it is
    never written to a file by this module.
    """
    choice = (preferred or "").strip()
    if choice:
        return choice
    for env_name in (ENV_PROXY, ENV_PROXY_INSTALLER):
        value = os.environ.get(env_name, "").strip()
        if value:
            return value
    return None


def obscura_serve_args(
    port: int = DEFAULT_OBSCURA_PORT,
    proxy: str | None = None,
    stealth: bool = True,
) -> list[str]:
    """argv for the `obscura serve` invocation.

    `["obscura", "serve", "--stealth"]` plus `--port <port>`, and when a proxy
    endpoint is resolved (see `resolve_proxy`) `--proxy <endpoint>` too - the
    first-class way code-first searches run through the residential proxy
    rather than the datacenter egress Google bot-checks. The endpoint comes
    only from configuration; this builds no default of its own.
    """
    args = ["obscura", "serve"]
    if stealth:
        args.append("--stealth")
    args += ["--port", str(port)]
    if proxy:
        args += ["--proxy", proxy]
    return args


def obscura_serve_command(
    port: int = DEFAULT_OBSCURA_PORT,
    proxy: str | None = None,
    stealth: bool = True,
) -> str:
    """The `obscura serve` invocation as a displayable command line."""
    endpoint = resolve_proxy(proxy)
    return " ".join(obscura_serve_args(port, proxy=endpoint, stealth=stealth))


def obscura_serve_command_redacted(
    port: int = DEFAULT_OBSCURA_PORT,
    proxy: str | None = None,
    stealth: bool = True,
) -> str:
    """The `obscura serve` invocation with any proxy credential redacted.

    Safe to log/report: `socks5://USER:PASS@HOST:PORT` becomes
    `socks5://***@HOST:PORT`. Use the plain `obscura_serve_command` only for
    actually launching the server, never for output.
    """
    return redact_proxy(obscura_serve_command(port, proxy=proxy, stealth=stealth))


def cdp_endpoint_reachable(base_url: str | None = None, timeout: float = 2.0) -> bool:
    """True when the Obscura CDP endpoint answers a /json/version probe.

    Never raises: an unreachable, refused, or malformed endpoint is the
    signal to fall back, not a crash.
    """
    base = base_url or cdp_url()
    url = base.rstrip("/") + "/json/version"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
        info = json.loads(body)
        return isinstance(info, dict) and bool(info.get("webSocketDebuggerUrl") or info.get("Browser"))
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return False


# --- transport selection -------------------------------------------------------


def resolve_transport(preferred: str | None = None) -> str:
    """Pick the browser transport: obscura default, chromium fallback.

    An explicit `preferred` (a --transport flag) wins outright. Otherwise the
    FLIGHTWATCH_TRANSPORT env var wins. With no explicit choice, obscura is
    selected when its CDP endpoint is reachable and chromium otherwise, with
    a clear log line when the fallback happens.
    """
    choice = (preferred or "").strip()
    if not choice:
        choice = os.environ.get(ENV_TRANSPORT, "").strip()
    if choice:
        if choice not in _TRANSPORT_NAMES:
            raise FetchError(
                f"unknown transport {choice!r}; expected one of {', '.join(_TRANSPORT_NAMES)}"
            )
        return choice
    if cdp_endpoint_reachable():
        return OBSCURA
    _log(
        f"Obscura CDP endpoint unreachable at {cdp_url()}; "
        "falling back to plain chromium (start it with "
        "`obscura serve --stealth --port 9333`, or set "
        f"{ENV_CDP_URL}, or {ENV_TRANSPORT}=chromium to skip the probe)"
    )
    return CHROMIUM


# --- consent interstitial + bot-check handling --------------------------------


def _is_consent_url(url: str) -> bool:
    return any(marker in url for marker in _CONSENT_HOST_MARKERS)


def _is_bot_check_url(url: str) -> bool:
    return any(marker in url for marker in _BOT_CHECK_MARKERS)


def _page_is_bot_check(page) -> bool:
    try:
        if _is_bot_check_url(page.url):
            return True
        text = page.inner_text("body", timeout=5000)[:2000].lower()
    except Exception:
        return False
    return any(marker in text for marker in _BOT_CHECK_MARKERS)


def is_bot_check_page(page) -> bool:
    """Public predicate: is the page a bot-check / "unusual traffic" page?"""
    return _page_is_bot_check(page)


def _find_consent_button(page, btn_text: str):
    """The first VISIBLE consent button matching `btn_text`, or None.

    Google's consent page renders duplicate buttons (one visible, one
    hidden) and re-renders them, so visibility is checked across all
    matches - the first match is not reliably the visible one.
    """
    try:
        loc = page.locator(f'button:has-text("{btn_text}")')
        n = loc.count()
    except Exception:
        return None
    for i in range(n):
        try:
            btn = loc.nth(i)
            if btn.is_visible():
                return btn
        except Exception:
            continue
    return None


def _click_consent_button(page) -> bool:
    """Click the consent dialog's accept button when one is present."""
    for btn_text in _CONSENT_BUTTONS:
        btn = _find_consent_button(page, btn_text)
        if btn is None:
            continue
        try:
            btn.click()
            return True
        except Exception:
            continue
    return False


def _wait_for(page, predicate: Callable[[], bool], deadline: float, poll: float = 0.5) -> bool:
    while time.monotonic() < deadline:
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(poll)
    return False


def handle_consent_interstitial(page, timeout: float = 15.0) -> None:
    """Get past Google's cookie-consent interstitial, or fail the flow.

    Google answers some client IPs with a redirect to consent.google.com
    before the search page ever renders. This waits for the wall to appear
    (the redirect or the accept button can lag the initial render), clicks
    "Accept all" (or "I agree"), and keeps re-clicking while the wall is up
    until it clears. A persistent interstitial raises FetchError: a flow
    failure is reported as a failure, never treated as empty results.
    """
    deadline = time.monotonic() + timeout
    # Wait briefly for the consent state to materialize (the redirect or the
    # in-page dialog can lag the initial render).
    _wait_for(
        page,
        lambda: _is_consent_url(page.url) or _consent_button_present(page),
        min(deadline, time.monotonic() + 5.0),
    )

    while True:
        on_consent_url = _is_consent_url(page.url)
        button_up = _consent_button_present(page)
        if not on_consent_url and not button_up:
            break  # cleared
        if not button_up:
            # On the consent host with no accept button yet (the dialog
            # re-renders; or a captcha-style interstitial that never shows
            # one): wait for it while the deadline allows, then fail -
            # a flow failure, never empty results.
            if not _wait_for(page, _consent_button_present, deadline):
                raise FetchError(
                    "Google's consent interstitial is up but no accept button "
                    "was clickable; treating this as a flow failure, not empty results"
                )
            continue
        if not _click_consent_button(page):
            raise FetchError(
                "Google's consent interstitial is up but no accept button "
                "was clickable; treating this as a flow failure, not empty results"
            )
        if _wait_for(
            page,
            lambda: not _is_consent_url(page.url) and not _consent_button_present(page),
            min(deadline, time.monotonic() + 4.0),
        ):
            continue  # cleared; loop confirms and exits
        # The click may need a moment (navigation, a second dialog);
        # loop and re-click while the deadline allows.
        if time.monotonic() >= deadline:
            raise FetchError(
                "the Google consent interstitial did not clear after "
                "clicking accept; treating this as a flow failure, not empty results"
            )

    # The consent click navigates; give the page a moment to settle.
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass


def _consent_button_present(page) -> bool:
    return any(_find_consent_button(page, t) is not None for t in _CONSENT_BUTTONS)


def ensure_no_bot_check(page) -> None:
    """Raise when the page is a bot-check page (never pass it as results)."""
    if _page_is_bot_check(page):
        raise FetchError(
            f"Google served a bot-check page ({page.url}); treating this as "
            "a flow failure, not empty results"
        )


# --- the Obscura CDP connection ------------------------------------------------


def connect_obscura_over_cdp(pw, base_url: str | None = None):
    """Connect Playwright to the local Obscura CDP endpoint.

    Raises FetchError (a clear, catchable flow failure) when the endpoint is
    unreachable or refuses the connection.
    """
    url = base_url or cdp_url()
    try:
        return pw.chromium.connect_over_cdp(url, timeout=30000)
    except Exception as exc:
        raise FetchError(
            f"cannot connect to the Obscura CDP endpoint at {url}: {exc}. "
            "Is `obscura serve --stealth` running? Falling back is the "
            "caller's decision; this flow failed."
        ) from exc


# --- the fetch-layer transport ------------------------------------------------


# How many loads the Obscura fetch transport takes before giving up on a
# transient throttle, and the back-off between them. The 2026-12-13 live
# proxy trial proved a reload clears the sgsync -> sorry/index throttle most
# of the time; a throttle that survives every attempt is still a flow
# failure, never empty results. Every wait inside the retry loop - goto,
# consent window, back-off - is clamped to the caller's `timeout` budget so
# the retries cannot multiply the fetch beyond what the caller allowed.
FETCH_THROTTLE_ATTEMPTS = 3
FETCH_THROTTLE_BACKOFF_SECONDS = 5.0


def obscura_transport(url: str, timeout: float) -> str:
    """Fetch a URL as a rendered page body through Obscura over CDP.

    Registers as the `obscura` fetch transport. Connects to the local
    Obscura CDP endpoint, opens the page, handles the consent interstitial,
    and returns the page HTML so the fetch layer's payload parsing sees the
    same shape as the HTTP transport. A bot-check page (google.com/sorry/...)
    is a transient throttle: the load is retried with a brief back-off up to
    FETCH_THROTTLE_ATTEMPTS times before the failure is reported - never as
    empty results. The retries stay inside `timeout`: every load, consent
    window, and back-off is clamped to the time remaining in the budget.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise FetchError(
            "playwright is not installed; the Obscura transport cannot run"
        ) from exc

    with sync_playwright() as pw:
        browser = connect_obscura_over_cdp(pw)
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = context.new_page()
        try:
            last_exc: FetchError | None = None
            deadline = time.monotonic() + timeout
            for attempt in range(FETCH_THROTTLE_ATTEMPTS):
                remaining = deadline - time.monotonic()
                if remaining <= 0 and last_exc is not None:
                    raise last_exc
                # Playwright treats timeout=0 as "no timeout", not "instant".
                goto_ms = max(min(max(timeout, 60.0), max(remaining, 0.0)), 1.0) * 1000
                page.goto(url, wait_until="domcontentloaded", timeout=goto_ms)
                # The consent dialog renders seconds after DOMContentLoaded
                # and after a redirect chain that can eat a short budget;
                # give it a generous window, clamped to the flow budget -
                # a wall that never clears still fails.
                handle_consent_interstitial(page, timeout=min(30.0, max(deadline - time.monotonic(), 0.0)))
                try:
                    ensure_no_bot_check(page)
                except FetchError as exc:
                    last_exc = exc
                    if attempt + 1 < FETCH_THROTTLE_ATTEMPTS:
                        backoff = min(FETCH_THROTTLE_BACKOFF_SECONDS, max(deadline - time.monotonic(), 0.0))
                        _log(
                            f"throttled on load (attempt {attempt + 1}/"
                            f"{FETCH_THROTTLE_ATTEMPTS}); backing off "
                            f"{backoff:.0f}s and retrying"
                        )
                        time.sleep(backoff)
                        continue
                    raise
                html = page.content()
                return html
            # Unreachable: the loop either returns or raises.
            raise last_exc or FetchError("the Obscura fetch never completed")
        finally:
            try:
                page.close()
            except Exception:
                pass
            try:
                browser.close()
            except Exception:
                pass


register_transport(OBSCURA, obscura_transport)