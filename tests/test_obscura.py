"""Offline tests for the Obscura transport module.

Everything here runs without a browser or network: the CDP reachability probe
is tested against fake urlopen answers, the transport selection against env
vars, and the consent-interstitial handling against a fake page object that
replays the wire shapes Google actually serves (a consent.google.com redirect
and the in-page "Accept all" dialog).
"""

import io
import json
import unittest
import urllib.error
from unittest import mock

from flightwatch import obscura
from flightwatch.fetch import FetchError


def _fake_urlopen(payload: dict | str, *, fail: Exception | None = None):
    """A urlopen stand-in returning a JSON (or raw) response body."""
    body = payload if isinstance(payload, str) else json.dumps(payload)
    buf = io.BytesIO(body.encode())

    def urlopen(req, timeout=None):
        if fail is not None:
            raise fail
        return mock.MagicMock(
            __enter__=mock.MagicMock(return_value=mock.MagicMock(read=lambda: buf.getvalue())),
            __exit__=mock.MagicMock(return_value=False),
        )

    return urlopen


    def count(self):
        return 1

    def is_visible(self):
        return self._visible

    def click(self):
        self.clicks.append(True)


class _NoMatch(Exception):
    """Stands in for Playwright's zero-match locator (count() == 0)."""


class _FakeLocator:
    def __init__(self, buttons):
        self._buttons = buttons

    @property
    def first(self):
        return self._buttons[0] if self._buttons else None

    def count(self):
        return len(self._buttons)

    def nth(self, i):
        return self._buttons[i]


class _FakePage:
    """A page object shaped like Playwright's: url, locator, goto."""

    def __init__(self, url="https://www.google.com/travel/flights?q=x",
                 buttons=None, body_text="", navigations=0):
        self.url = url
        self._buttons = buttons or []
        self._body_text = body_text
        self.navigations = navigations
        self.load_state_waits = 0
        self.on_accept = None

    # The consent dialog: `button:has-text("Accept all")` / "I agree".
    def locator(self, selector):
        for wanted in ("Accept all", "I agree"):
            if wanted in selector:
                matches = [b for b in self._buttons if b.text == wanted]
                if matches:
                    return _FakeLocator(matches)
                raise _NoMatch(selector)
        raise AssertionError(f"unexpected locator: {selector}")

    def set_accept(self, on_accept):
        """What clicking the accept button does to this page."""
        self.on_accept = on_accept

    def inner_text(self, selector, timeout=None):
        return self._body_text

    def wait_for_load_state(self, state, timeout=None):
        self.load_state_waits += 1


class _ConsentButton:
    """A consent-dialog button; clicking it runs the page's `on_accept`."""

    def __init__(self, page, text="Accept all", visible=True):
        self.page = page
        self.text = text
        self._visible = visible

    def count(self):
        return 1

    def is_visible(self):
        return self._visible

    def click(self):
        if self.page.on_accept is not None:
            self.page.on_accept(self.page)


class CdpReachabilityTests(unittest.TestCase):
    def test_reachable_when_version_answers(self):
        payload = {"Browser": "Chrome/145.0.0.0", "webSocketDebuggerUrl": "ws://x/devtools/browser/1"}
        with mock.patch.object(obscura.urllib.request, "urlopen", _fake_urlopen(payload)):
            self.assertTrue(obscura.cdp_endpoint_reachable("http://127.0.0.1:9333"))

    def test_unreachable_on_connection_refused(self):
        with mock.patch.object(
            obscura.urllib.request, "urlopen",
            _fake_urlopen({}, fail=urllib.error.URLError("refused")),
        ):
            self.assertFalse(obscura.cdp_endpoint_reachable("http://127.0.0.1:9333"))

    def test_unreachable_on_garbage_body(self):
        with mock.patch.object(obscura.urllib.request, "urlopen", _fake_urlopen("<html>nope</html>")):
            self.assertFalse(obscura.cdp_endpoint_reachable("http://127.0.0.1:9333"))

    def test_default_cdp_url_from_env(self):
        with mock.patch.dict(obscura.os.environ, {obscura.ENV_CDP_URL: "http://127.0.0.1:9999"}):
            self.assertEqual(obscura.cdp_url(), "http://127.0.0.1:9999")
        with mock.patch.dict(obscura.os.environ, {}, clear=True):
            self.assertEqual(obscura.cdp_url(), obscura.DEFAULT_CDP_URL)


class ResolveTransportTests(unittest.TestCase):
    def test_explicit_choice_wins_without_probe(self):
        for name in ("http_json", "chromium", "obscura"):
            self.assertEqual(obscura.resolve_transport(name), name)

    def test_env_choice_wins(self):
        with mock.patch.dict(obscura.os.environ, {obscura.ENV_TRANSPORT: "chromium"}, clear=True):
            self.assertEqual(obscura.resolve_transport(), "chromium")

    def test_unknown_choice_raises(self):
        with self.assertRaises(FetchError):
            obscura.resolve_transport("phantom")

    def test_default_is_obscura_when_reachable(self):
        with mock.patch.dict(obscura.os.environ, {}, clear=True), \
             mock.patch.object(obscura, "cdp_endpoint_reachable", return_value=True):
            self.assertEqual(obscura.resolve_transport(), "obscura")

    def test_default_falls_back_to_chromium_when_unreachable(self):
        with mock.patch.dict(obscura.os.environ, {}, clear=True), \
             mock.patch.object(obscura, "cdp_endpoint_reachable", return_value=False):
            self.assertEqual(obscura.resolve_transport(), "chromium")


class ConsentInterstitialTests(unittest.TestCase):
    def test_duplicate_buttons_first_hidden_clicks_the_visible_one(self):
        # Google's consent page renders each button twice (one hidden); the
        # visible one must win even when it is not the first match.
        page = _FakePage(url="https://consent.google.com/c/o?continue=x")
        hidden = _ConsentButton(page, "Accept all", visible=False)
        visible = _ConsentButton(page, "Accept all", visible=True)
        page._buttons = [hidden, visible]
        page.set_accept(lambda p: (setattr(p, "url", "https://www.google.com/travel/flights?q=x"),
                                   p._buttons.clear()))
        obscura.handle_consent_interstitial(page, timeout=2)  # must not raise
        self.assertEqual(page.url, "https://www.google.com/travel/flights?q=x")

    def test_consent_redirect_is_clicked_and_cleared(self):
        # Google redirects to consent.google.com; clicking "Accept all"
        # bounces back to the search page and dismisses the dialog.
        page = _FakePage(url="https://consent.google.com/save?continue=x")
        page._buttons = [_ConsentButton(page, "Accept all")]
        page.set_accept(lambda p: (setattr(p, "url", "https://www.google.com/travel/flights?q=x"),
                                   p._buttons.clear()))
        obscura.handle_consent_interstitial(page, timeout=2)
        self.assertEqual(page.url, "https://www.google.com/travel/flights?q=x")
        self.assertGreaterEqual(page.load_state_waits, 1)

    def test_in_page_dialog_is_clicked(self):
        # The dialog can appear in-page on the search URL itself; clicking
        # accept dismisses it.
        page = _FakePage(url="https://www.google.com/travel/flights?q=x&consent=1")
        page._buttons = [_ConsentButton(page, "Accept all")]
        page.set_accept(lambda p: p._buttons.clear())
        obscura.handle_consent_interstitial(page, timeout=2)  # must not raise

    def test_i_agree_alternative_button(self):
        page = _FakePage(url="https://consent.google.com/save?continue=x")
        page._buttons = [_ConsentButton(page, "I agree")]
        page.set_accept(lambda p: (setattr(p, "url", "https://www.google.com/travel/flights?q=x"),
                                   p._buttons.clear()))
        obscura.handle_consent_interstitial(page, timeout=2)  # must not raise

    def test_clean_page_is_a_noop(self):
        page = _FakePage()
        obscura.handle_consent_interstitial(page, timeout=0.2)  # no buttons, no redirect

    def test_persistent_interstitial_is_a_failure_not_empty_results(self):
        # The accept button exists but the page stays on consent.google.com:
        # a flow failure, never "no results".
        page = _FakePage(url="https://consent.google.com/save?continue=x")
        page._buttons = [_ConsentButton(page, "Accept all")]  # no on_accept: click does nothing
        with self.assertRaises(FetchError):
            obscura.handle_consent_interstitial(page, timeout=0.5)

    def test_consent_wall_without_button_is_a_failure(self):
        page = _FakePage(url="https://consent.google.com/save?continue=x")
        page._buttons = []
        # No clickable button at all: fail rather than wait out the timeout
        # and pass the wall through as results.
        with self.assertRaises(FetchError):
            obscura.handle_consent_interstitial(page, timeout=0.5)


class BotCheckTests(unittest.TestCase):
    def test_unusual_traffic_url_is_a_failure(self):
        page = _FakePage(url="https://www.google.com/sorry/index?continue=x")
        with self.assertRaises(FetchError):
            obscura.ensure_no_bot_check(page)

    def test_unusual_traffic_text_is_a_failure(self):
        page = _FakePage(body_text="more unusual traffic from your computer network")
        with self.assertRaises(FetchError):
            obscura.ensure_no_bot_check(page)

    def test_normal_page_passes(self):
        page = _FakePage(body_text="Best travel")
        obscura.ensure_no_bot_check(page)  # must not raise


class ObscuraTransportTests(unittest.TestCase):
    def test_transport_is_registered(self):
        from flightwatch.fetch import _TRANSPORTS
        self.assertIn("obscura", _TRANSPORTS)
        self.assertIs(_TRANSPORTS["obscura"], obscura.obscura_transport)

    def test_connect_failure_is_a_fetch_error(self):
        pw = mock.MagicMock()
        pw.chromium.connect_over_cdp.side_effect = Exception("connection refused")
        with self.assertRaises(FetchError):
            obscura.connect_obscura_over_cdp(pw, "http://127.0.0.1:9333")


if __name__ == "__main__":
    unittest.main()