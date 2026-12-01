"""Watch model: the declarative config that describes one price watch.

A watch is parsed, validated, and normalised here before anything else touches
it. Everything downstream (fetch, store, alert) takes a Watch, never raw dicts,
so adding the captain's future 2nd watch (explicit date range, cabin class,
specific airline) is a config change plus at most one new selector, never a
schema migration.

YAML is the on-disk format (documented in README.md). PyYAML is not a runtime
dependency of this project, so the loader falls back to a small built-in YAML
subset parser that handles exactly the constructs watch files use: nested block
mappings, block sequences, inline scalars, and comments. That keeps the runtime
dependency list at the Python standard library.
"""

from __future__ import annotations

import datetime as _dt
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .fareguard import FareGuard as FareGuardConfig

WATCH_SCHEMA_VERSION = 1

# Cabin classes, cheapest first. `any` lets a watch span several.
CABINS = ("economy", "premium_economy", "business", "first", "any")

# Trip shape. `price_first` is the flexible-date cheapest-fare mode; the
# `availability_first` mode is the forward-compatible slot for the captain's
# later availability watch (fixed dates + class + airline).
MODES = ("price_first", "availability_first")

# Alert trigger semantics.
ALERT_RULES = ("new_all_time_low", "drop_below_recent_low")

SCHEMA_VERSION_FIELD = "schema_version"


class WatchError(ValueError):
    """A watch config is malformed, inconsistent, or unsupported."""


# --- cabin / currency helpers ------------------------------------------------


def cabin_to_google(cabin: str) -> str:
    """Map our cabin token to the phrase Google Flights' NL query understands."""
    return {
        "economy": "economy",
        "premium_economy": "premium economy",
        "business": "business",
        "first": "first",
        "any": "",
    }[cabin]


def currency_for_origin(origin: str) -> str:
    """Default currency for an origin airport, per the captain's settled rule."""
    return {
        "FRA": "EUR",
        "SIN": "SGD",
        "SFO": "USD",
        "LHR": "GBP",
        "CDG": "EUR",
        "MUC": "EUR",
        "BER": "EUR",
        "JFK": "USD",
        "LAX": "USD",
        "ORD": "USD",
        "NRT": "JPY",
        "HND": "JPY",
        "DXB": "AED",
        "AMS": "EUR",
        "MAD": "EUR",
        "BCN": "EUR",
        "FCO": "EUR",
        "ZRH": "CHF",
        "VIE": "EUR",
        "IST": "TRY",
        "DOH": "QAR",
    }.get(origin.upper(), "EUR")


# --- stop policy -------------------------------------------------------------


@dataclass(frozen=True)
class StopPolicy:
    """How many stops an acceptable fare may have.

    `max_stops` is the hard ceiling from the requirement; `prefer_nonstop`
    keeps non-stop ahead of cheaper 1-stop options in the ranking, which is how
    watch #1 states "1-stop is acceptable, non-stop preferred".
    """

    max_stops: int = 1
    prefer_nonstop: bool = True

    def accepts(self, stops: int) -> bool:
        return stops <= self.max_stops


# --- date window -------------------------------------------------------------


@dataclass(frozen=True)
class DateWindow:
    """Rolling look-ahead window of candidate departure dates.

    The scan horizon is indefinite (the watch only ends when the captain says
    stop), so this window is always anchored to "today" and slides forward on
    every poll. `days` is the primary horizon, `max_days` the optional stretch
    toward 6 months when extending is cheap.
    """

    days: int = 90
    max_days: int | None = None

    def departure_dates(self, today: _dt.date | None = None) -> list[str]:
        start = today or _dt.date.today()
        end = start + _dt.timedelta(days=self.days - 1)
        out = []
        day = start
        while day <= end:
            out.append(day.isoformat())
            day += _dt.timedelta(days=1)
        return out

    def extended_departure_dates(self, today: _dt.date | None = None) -> list[str]:
        """The stretched horizon, used only when the primary window is empty."""
        if self.max_days is None:
            return []
        start = today or _dt.date.today()
        out = []
        day = start + _dt.timedelta(days=self.days)
        end = start + _dt.timedelta(days=self.max_days - 1)
        while day <= end:
            out.append(day.isoformat())
            day += _dt.timedelta(days=1)
        return out


# --- alert rule --------------------------------------------------------------


@dataclass(frozen=True)
class AlertRule:
    """When to raise, and how often, for one watch.

    `new_all_time_low` fires when the captured cheapest fare beats every price
    ever stored for this watch. `drop_below_recent_low` fires when it falls at
    least `recent_drop_percent` below the recent low. Both are cheap to
    evaluate because the store is append-only and indexed.
    """

    rule: str = "new_all_time_low"
    recent_drop_percent: float = 10.0
    recent_window_days: int = 14
    repeat_until_cleared: bool = True

    def validate(self) -> None:
        if self.rule not in ALERT_RULES:
            raise WatchError(
                f"alert.rule must be one of {list(ALERT_RULES)}, got {self.rule!r}"
            )
        if not 0 < self.recent_drop_percent <= 100:
            raise WatchError("alert.recent_drop_percent must be in (0, 100]")
        if self.recent_window_days < 1:
            raise WatchError("alert.recent_window_days must be >= 1")


# --- delivery ----------------------------------------------------------------


@dataclass(frozen=True)
class Delivery:
    """How an alert reaches the captain.

    Two channels, both mandatory per the captain's settled default:
    `captain_hold` writes the durable firstmate captain-held reminder that
    repeats until the captain clears it, and `summary_file` keeps the
    human-readable monitor output the captain can read directly.
    """

    captain_hold: bool = True
    summary_file: str = ""
    captain_hold_task: str = ""

    def validate(self) -> None:
        if not self.captain_hold and not self.summary_file:
            raise WatchError(
                "delivery needs at least one channel: captain_hold or summary_file"
            )


# --- the watch ---------------------------------------------------------------


@dataclass(frozen=True)
class Watch:
    """One price watch, fully validated."""

    watch_id: str
    origin: str
    destination: str
    mode: str = "price_first"
    trip: str = "oneway"
    cabins: tuple[str, ...] = ("economy",)
    date_window: DateWindow = field(default_factory=DateWindow)
    stop_policy: StopPolicy = field(default_factory=StopPolicy)
    min_stay_days: int = 0
    return_flexibility_days: tuple[int, int] = (0, 0)
    alert: AlertRule = field(default_factory=AlertRule)
    delivery: Delivery = field(default_factory=Delivery)
    currency: str = ""
    source: str = "google_flights"
    transport: str = "http_json"
    interval_hours: int = 6
    # Forward-compatible, unused by watch #1, present so the captain's later
    # availability watch is a config change only.
    airlines: tuple[str, ...] = ()
    depart_after: str = ""
    depart_before: str = ""
    return_after: str = ""
    return_before: str = ""
    passengers: int = 1
    notes: str = ""
    # The fare guard: thresholds for refusing Google's placeholder fares
    # before they are stored. Zero means 'use the module default', so a watch
    # that does not set any of them keeps the documented defaults.
    fare_guard: FareGuardConfig = field(default_factory=FareGuardConfig)

    def validate(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", self.watch_id):
            raise WatchError(
                "watch_id must be a slug (letters, digits, dot, dash, underscore): "
                f"{self.watch_id!r}"
            )
        for code in (self.origin, self.destination):
            if not re.fullmatch(r"[A-Z]{3}", code):
                raise WatchError(f"airport code must be 3 upper-case letters: {code!r}")
        if self.origin == self.destination:
            raise WatchError("origin and destination must differ")
        if self.mode not in MODES:
            raise WatchError(f"mode must be one of {list(MODES)}, got {self.mode!r}")
        if self.trip not in ("oneway", "roundtrip"):
            raise WatchError("trip must be oneway or roundtrip")
        if not self.cabins:
            raise WatchError("cabins must list at least one cabin")
        for cabin in self.cabins:
            if cabin not in CABINS:
                raise WatchError(
                    f"cabin must be one of {list(CABINS)}, got {cabin!r}"
                )
        if self.date_window.days < 1:
            raise WatchError("date_window.days must be >= 1")
        if self.date_window.max_days is not None:
            if self.date_window.max_days < self.date_window.days:
                raise WatchError(
                    "date_window.max_days must be >= date_window.days"
                )
            if self.date_window.max_days > 366:
                raise WatchError("date_window.max_days must be <= 366")
        if self.stop_policy.max_stops < 0 or self.stop_policy.max_stops > 2:
            raise WatchError("stop_policy.max_stops must be 0, 1, or 2")
        if self.trip == "oneway":
            if self.min_stay_days < 0:
                raise WatchError("min_stay_days must be >= 0")
        else:
            if self.min_stay_days < 1:
                raise WatchError("a round-trip watch needs min_stay_days >= 1")
        lo, hi = self.return_flexibility_days
        if lo < 0 or hi < lo:
            raise WatchError(
                "return_flexibility_days must be [min, max] with min <= max"
            )
        self.alert.validate()
        self.delivery.validate()
        if self.interval_hours < 1:
            raise WatchError("interval_hours must be >= 1")
        if self.passengers < 1 or self.passengers > 9:
            raise WatchError("passengers must be in [1, 9]")
        try:
            self.fare_guard.validate()
        except ValueError as exc:
            raise WatchError(str(exc)) from exc
        if not self.currency:
            raise WatchError("currency must be set (defaulted from origin)")
        if len(self.currency) != 3 or not self.currency.isalpha():
            raise WatchError("currency must be a 3-letter ISO code")

    # -- ranking -------------------------------------------------------------

    def prefers_nonstop(self) -> bool:
        return self.stop_policy.prefer_nonstop

    def cabin_phrases(self) -> list[str]:
        return [cabin_to_google(c) for c in self.cabins]

    # -- serialisation -------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            SCHEMA_VERSION_FIELD: WATCH_SCHEMA_VERSION,
            "watch_id": self.watch_id,
            "origin": self.origin,
            "destination": self.destination,
            "mode": self.mode,
            "trip": self.trip,
            "cabins": list(self.cabins),
            "date_window": {
                "days": self.date_window.days,
                "max_days": self.date_window.max_days,
            },
            "stop_policy": {
                "max_stops": self.stop_policy.max_stops,
                "prefer_nonstop": self.stop_policy.prefer_nonstop,
            },
            "min_stay_days": self.min_stay_days,
            "return_flexibility_days": list(self.return_flexibility_days),
            "alert": {
                "rule": self.alert.rule,
                "recent_drop_percent": self.alert.recent_drop_percent,
                "recent_window_days": self.alert.recent_window_days,
                "repeat_until_cleared": self.alert.repeat_until_cleared,
            },
            "delivery": {
                "captain_hold": self.delivery.captain_hold,
                "summary_file": self.delivery.summary_file,
                "captain_hold_task": self.delivery.captain_hold_task,
            },
            "currency": self.currency,
            "source": self.source,
            "transport": self.transport,
            "interval_hours": self.interval_hours,
            "airlines": list(self.airlines),
            "depart_after": self.depart_after,
            "depart_before": self.depart_before,
            "return_after": self.return_after,
            "return_before": self.return_before,
            "passengers": self.passengers,
            "notes": self.notes,
            "fare_guard": {
                "min_flat_run_days": self.fare_guard.min_flat_run_days,
                "far_future_days": self.fare_guard.far_future_days,
                "max_flat_spread": self.fare_guard.max_flat_spread,
                "min_duration_minutes": self.fare_guard.min_duration_minutes,
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Watch":
        if not isinstance(data, dict):
            raise WatchError("a watch config must be a mapping")
        unknown = set(data) - set(_TOP_KEYS) - {SCHEMA_VERSION_FIELD}
        if unknown:
            raise WatchError(
                "unknown watch keys (the schema is intentionally closed so a typo "
                f"never reads as a default): {sorted(unknown)}"
            )
        version = data.get(SCHEMA_VERSION_FIELD, WATCH_SCHEMA_VERSION)
        if version != WATCH_SCHEMA_VERSION:
            raise WatchError(
                f"unsupported watch schema_version {version!r}; "
                f"expected {WATCH_SCHEMA_VERSION}"
            )
        for key in ("watch_id", "origin", "destination"):
            if not isinstance(data.get(key), str) or not data[key]:
                raise WatchError(f"{key} is required and must be a non-empty string")

        origin = data["origin"].strip().upper()
        destination = data["destination"].strip().upper()
        watch_id = data["watch_id"].strip()

        dw = _as_mapping(data.get("date_window"), "date_window")
        window = DateWindow(
            days=_as_int(dw.get("days", 90), "date_window.days"),
            max_days=(
                None
                if dw.get("max_days") is None
                else _as_int(dw["max_days"], "date_window.max_days")
            ),
        )

        sp = _as_mapping(data.get("stop_policy"), "stop_policy")
        stops = StopPolicy(
            max_stops=_as_int(sp.get("max_stops", 1), "stop_policy.max_stops"),
            prefer_nonstop=_as_bool(
                sp.get("prefer_nonstop", True), "stop_policy.prefer_nonstop"
            ),
        )

        al = _as_mapping(data.get("alert"), "alert")
        alert = AlertRule(
            rule=_as_str(al.get("rule", "new_all_time_low"), "alert.rule"),
            recent_drop_percent=_as_float(
                al.get("recent_drop_percent", 10.0), "alert.recent_drop_percent"
            ),
            recent_window_days=_as_int(
                al.get("recent_window_days", 14), "alert.recent_window_days"
            ),
            repeat_until_cleared=_as_bool(
                al.get("repeat_until_cleared", True), "alert.repeat_until_cleared"
            ),
        )

        dl = _as_mapping(data.get("delivery"), "delivery")
        delivery = Delivery(
            captain_hold=_as_bool(
                dl.get("captain_hold", True), "delivery.captain_hold"
            ),
            summary_file=_as_str(dl.get("summary_file", ""), "delivery.summary_file"),
            captain_hold_task=_as_str(
                dl.get("captain_hold_task", ""), "delivery.captain_hold_task"
            ),
        )

        cabins = data.get("cabins", ["economy"])
        if isinstance(cabins, str):
            cabins = [cabins]
        if not isinstance(cabins, list) or not all(isinstance(c, str) for c in cabins):
            raise WatchError("cabins must be a string or a list of strings")
        cabins = tuple(c.strip().lower().replace(" ", "_") for c in cabins)

        flexibility = data.get("return_flexibility_days", [0, 0])
        if isinstance(flexibility, (int, float)) and not isinstance(flexibility, bool):
            flexibility = [flexibility, flexibility]
        if not isinstance(flexibility, (list, tuple)) or len(flexibility) != 2:
            raise WatchError(
                "return_flexibility_days must be a [min, max] pair of days"
            )
        flexibility = (
            _as_int(flexibility[0], "return_flexibility_days[0]"),
            _as_int(flexibility[1], "return_flexibility_days[1]"),
        )

        airlines = data.get("airlines", [])
        if isinstance(airlines, str):
            airlines = [airlines]
        if not isinstance(airlines, (list, tuple)) or not all(
            isinstance(a, str) for a in airlines
        ):
            raise WatchError("airlines must be a string or a list of strings")

        currency = data.get("currency") or currency_for_origin(origin)

        watch = cls(
            watch_id=watch_id,
            origin=origin,
            destination=destination,
            mode=_as_str(data.get("mode", "price_first"), "mode"),
            trip=_as_str(data.get("trip", "oneway"), "trip"),
            cabins=cabins,
            date_window=window,
            stop_policy=stops,
            min_stay_days=_as_int(data.get("min_stay_days", 0), "min_stay_days"),
            return_flexibility_days=flexibility,
            alert=alert,
            delivery=delivery,
            currency=_as_str(currency, "currency").strip().upper(),
            source=_as_str(data.get("source", "google_flights"), "source"),
            transport=_as_str(data.get("transport", "http_json"), "transport"),
            interval_hours=_as_int(data.get("interval_hours", 6), "interval_hours"),
            airlines=tuple(a.strip().upper() for a in airlines),
            depart_after=_as_str(data.get("depart_after", ""), "depart_after"),
            depart_before=_as_str(data.get("depart_before", ""), "depart_before"),
            return_after=_as_str(data.get("return_after", ""), "return_after"),
            return_before=_as_str(data.get("return_before", ""), "return_before"),
            passengers=_as_int(data.get("passengers", 1), "passengers"),
            notes=_as_str(data.get("notes", ""), "notes"),
            fare_guard=_fare_guard_from_dict(data.get("fare_guard")),
        )
        watch.validate()
        return watch


def _fare_guard_from_dict(value: Any) -> FareGuardConfig:
    """Parse the optional `fare_guard` mapping; absent means all module defaults."""
    mapping = _as_mapping(value, "fare_guard") if value is not None else {}
    return FareGuardConfig(
        min_flat_run_days=_as_int(
            mapping.get("min_flat_run_days", 0), "fare_guard.min_flat_run_days"
        ),
        far_future_days=_as_int(
            mapping.get("far_future_days", 0), "fare_guard.far_future_days"
        ),
        max_flat_spread=_as_int(
            mapping.get("max_flat_spread", 0), "fare_guard.max_flat_spread"
        ),
        min_duration_minutes=_as_int(
            mapping.get("min_duration_minutes", 0), "fare_guard.min_duration_minutes"
        ),
    )


_TOP_KEYS = {
    "watch_id",
    "origin",
    "destination",
    "mode",
    "trip",
    "cabins",
    "date_window",
    "stop_policy",
    "min_stay_days",
    "return_flexibility_days",
    "alert",
    "delivery",
    "currency",
    "source",
    "transport",
    "interval_hours",
    "airlines",
    "depart_after",
    "depart_before",
    "return_after",
    "return_before",
    "passengers",
    "notes",
    "fare_guard",
}


# --- typed coercion helpers --------------------------------------------------


def _as_mapping(value: Any, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise WatchError(f"{name} must be a mapping")
    return value


def _as_str(value: Any, name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise WatchError(f"{name} must be a string")
    return value.strip()


def _as_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise WatchError(f"{name} must be an integer")
    return value


def _as_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WatchError(f"{name} must be a number")
    return float(value)


def _as_bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "yes", "on", "1"):
            return True
        if low in ("false", "no", "off", "0"):
            return False
    raise WatchError(f"{name} must be a boolean")


# --- loading -----------------------------------------------------------------


def parse_watch_text(text: str) -> Watch:
    """Parse watch config text (JSON, or our YAML subset) into a Watch."""
    stripped = text.lstrip()
    if stripped.startswith("{"):
        data = json.loads(text)
    else:
        data = _parse_yaml_subset(text)
    return Watch.from_dict(data)


def load_watch(path: str | Path) -> Watch:
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise WatchError(f"cannot read watch file {p}: {exc}") from exc
    return parse_watch_text(text)


def dump_watch(watch: Watch) -> str:
    """Serialise a watch back to the documented YAML subset."""
    d = watch.to_dict()
    lines = [f"# flightwatch watch {watch.watch_id}", "# schema v1 - see README.md"]
    _emit(lines, d, 0)
    return "\n".join(lines) + "\n"


def _emit(lines: list[str], value: Any, indent: int) -> None:
    pad = "  " * indent
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(v, dict):
                lines.append(f"{pad}{k}:")
                _emit(lines, v, indent + 1)
            elif isinstance(v, list):
                if not v:
                    lines.append(f"{pad}{k}: []")
                elif all(isinstance(x, (str, int, float)) for x in v):
                    rendered = ", ".join(
                        f'"{x}"' if isinstance(x, str) else str(x) for x in v
                    )
                    lines.append(f"{pad}{k}: [{rendered}]")
                else:
                    lines.append(f"{pad}{k}:")
                    for item in v:
                        lines.append(f"{pad}  - {item}")
            elif isinstance(v, bool):
                lines.append(f"{pad}{k}: {'true' if v else 'false'}")
            elif v == "":
                lines.append(f"{pad}{k}: \"\"")
            elif v is None:
                lines.append(f"{pad}{k}: null")
            else:
                lines.append(f"{pad}{k}: {v}")


# --- YAML subset parser ------------------------------------------------------
#
# Enough of YAML for watch configs: comments, block mappings, nested mappings,
# block sequences, inline `[a, b]` sequences, and quoted/bare scalars with
# true/false/null/int/float typing. Anything it cannot place is an error rather
# than a silent guess.


def _strip_comment(line: str) -> str:
    out = []
    quote = None
    for i, ch in enumerate(line):
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
            out.append(ch)
            continue
        if ch == "#":
            if not out or out[-1] in " \t":
                break
            continue
        out.append(ch)
    return "".join(out).rstrip()


def _scalar(text: str) -> Any:
    t = text.strip()
    if not t:
        return None
    if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'":
        return t[1:-1]
    if t.startswith("[") and t.endswith("]"):
        body = t[1:-1].strip()
        if not body:
            return []
        parts = _split_inline(body)
        return [_scalar(p) for p in parts]
    if t.startswith("{") and t.endswith("}"):
        body = t[1:-1].strip()
        out: dict[str, Any] = {}
        if body:
            for part in _split_inline(body):
                if ":" not in part:
                    raise WatchError(f"cannot parse inline mapping entry: {part!r}")
                k, v = part.split(":", 1)
                out[k.strip().strip("\"'")] = _scalar(v)
        return out
    low = t.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if low in ("null", "~"):
        return None
    try:
        return int(t)
    except ValueError:
        pass
    try:
        return float(t)
    except ValueError:
        pass
    return t


def _split_inline(body: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    quote = None
    cur: list[str] = []
    for ch in body:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
            cur.append(ch)
            continue
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    if cur:
        parts.append("".join(cur))
    return [p for p in (s.strip() for s in parts) if p != ""]


_BLOCK_RE = re.compile(r"^[|>][+-]?\s*$")


def _parse_yaml_subset(text: str) -> dict[str, Any]:
    """Parse the YAML subset watch files use into a dict.

    Supports: comments, block mappings, nested mappings, block sequences,
    inline `[a, b]` sequences and `{k: v}` mappings, quoted or bare scalars
    typed as bool/null/int/float/str, and `|`/`>` block scalars. Indentation
    decides nesting, so a line's indent is compared against its parent's, never
    guessed. Anything the subset cannot place raises WatchError rather than
    silently dropping the key.
    """
    # A block scalar (`notes: >-`) consumes the following more-indented lines
    # verbatim, so it is folded before the line-by-line parse sees them.
    folded = _fold_block_scalars(text)
    lines: list[tuple[int, str]] = []
    for lineno, raw in enumerate(folded.splitlines(), 1):
        line = _strip_comment(raw)
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        leading = line[:indent]
        if "\t" in leading:
            raise WatchError(f"line {lineno}: tabs are not valid indentation")
        lines.append((indent, line.strip()))

    if not lines:
        return {}

    value, pos = _parse_block(lines, 0, lines[0][0])
    if pos != len(lines):
        raise WatchError(f"line {pos + 1}: unexpected content: {lines[pos][1]!r}")
    if not isinstance(value, dict):
        raise WatchError("a watch config must be a mapping at the top level")
    return value


def _fold_block_scalars(text: str) -> str:
    """Replace `|`/`>` block scalars with a single quoted scalar line.

    Only the constructs a watch config uses: a folded `>` with or without a
    strip chomper, and a literal `|`, each followed by lines indented deeper
    than their key.
    """
    raw_lines = text.splitlines()
    out: list[str] = []
    i = 0
    while i < len(raw_lines):
        line = raw_lines[i]
        stripped = line.strip()
        key_match = re.match(r"^(\s*)([A-Za-z_][A-Za-z0-9_.-]*):\s*([|>][+-]?)\s*(#.*)?$", line)
        if key_match:
            indent = len(key_match.group(1))
            key = key_match.group(2)
            style = key_match.group(3)
            body: list[str] = []
            j = i + 1
            while j < len(raw_lines):
                nxt = raw_lines[j]
                if not nxt.strip():
                    body.append("")
                    j += 1
                    continue
                nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                if nxt_indent <= indent:
                    break
                body.append(nxt.strip())
                j += 1
            while body and not body[-1]:
                body.pop()
            if style.startswith(">"):
                folded_text = " ".join(part for part in body if part)
            else:
                folded_text = "\n".join(body)
            escaped = folded_text.replace("\\", "\\\\").replace('"', '\\"')
            out.append(f"{' ' * indent}{key}: \"{escaped}\"")
            i = j
            continue
        out.append(line)
        i += 1
    return "\n".join(out)


def _parse_block(lines: list[tuple[int, str]], pos: int, indent: int) -> tuple[Any, int]:
    """Parse one mapping or sequence whose entries sit at `indent`."""
    if lines[pos][1].startswith("-") and (
        len(lines[pos][1]) == 1 or lines[pos][1][1] == " "
    ):
        return _parse_sequence(lines, pos, indent)
    return _parse_mapping(lines, pos, indent)


def _parse_mapping(
    lines: list[tuple[int, str]], pos: int, indent: int
) -> tuple[dict[str, Any], int]:
    out: dict[str, Any] = {}
    while pos < len(lines):
        line_indent, content = lines[pos]
        if line_indent < indent:
            break
        if line_indent > indent:
            raise WatchError(
                f"unexpected indentation before {content!r} "
                f"(expected {indent}, found {line_indent})"
            )
        if content.startswith("-") and (len(content) == 1 or content[1] == " "):
            raise WatchError(f"unexpected sequence item in a mapping: {content!r}")
        key, sep, rest = _partition_key(content)
        if not sep:
            raise WatchError(f"cannot parse mapping line: {content!r}")
        key = key.strip().strip("\"'")
        rest = rest.strip()
        pos += 1
        if rest:
            out[key] = _scalar(rest)
            continue
        if pos < len(lines) and lines[pos][0] > indent:
            child, pos = _parse_block(lines, pos, lines[pos][0])
            out[key] = child
        elif (
            pos < len(lines)
            and lines[pos][0] == indent
            and lines[pos][1].startswith("-")
            and (len(lines[pos][1]) == 1 or lines[pos][1][1] == " ")
        ):
            # A sequence at the SAME indent as its key, which YAML allows.
            child, pos = _parse_sequence(lines, pos, indent)
            out[key] = child
        else:
            out[key] = None
    return out, pos


def _parse_sequence(
    lines: list[tuple[int, str]], pos: int, indent: int
) -> tuple[list[Any], int]:
    out: list[Any] = []
    while pos < len(lines):
        line_indent, content = lines[pos]
        if line_indent != indent:
            break
        if not (content.startswith("-") and (len(content) == 1 or content[1] == " ")):
            break
        item = content[1:].strip()
        pos += 1
        if not item:
            if pos < len(lines) and lines[pos][0] > indent:
                child, pos = _parse_block(lines, pos, lines[pos][0])
                out.append(child)
            else:
                out.append(None)
            continue
        key, sep, rest = _partition_key(item)
        if sep and not _looks_like_scalar(item):
            # `- key: value` opens a mapping that continues on following lines.
            child: dict[str, Any] = {}
            key = key.strip().strip("\"'")
            rest = rest.strip()
            child[key] = _scalar(rest) if rest else None
            item_indent = line_indent + 2
            while pos < len(lines) and lines[pos][0] > line_indent:
                child_key, child_sep, child_rest = _partition_key(lines[pos][1])
                if not child_sep:
                    raise WatchError(
                        f"cannot parse sequence-item mapping line: {lines[pos][1]!r}"
                    )
                child_key = child_key.strip().strip("\"'")
                child_rest = child_rest.strip()
                pos += 1
                if child_rest:
                    child[child_key] = _scalar(child_rest)
                    continue
                if pos < len(lines) and lines[pos][0] > item_indent:
                    grandchild, pos = _parse_block(lines, pos, lines[pos][0])
                    child[child_key] = grandchild
                else:
                    child[child_key] = None
            out.append(child)
        else:
            out.append(_scalar(item))
    return out, pos


def _partition_key(content: str) -> tuple[str, str, str]:
    """Split `key: value` on the first colon that is not inside quotes."""
    quote = None
    for i, ch in enumerate(content):
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
            continue
        if ch == ":":
            after = content[i + 1 :]
            if after == "" or after[0] in " \t":
                return content[:i], ":", after
    return content, "", ""


def _looks_like_scalar(item: str) -> bool:
    t = item.strip()
    return t.startswith(("[", "{", "\"'"))
