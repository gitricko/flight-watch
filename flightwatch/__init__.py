"""flightwatch: local flight-price watch (MVP)."""

from .watch import (
    CABINS,
    MODES,
    SCHEMA_VERSION_FIELD,
    WATCH_SCHEMA_VERSION,
    Watch,
    WatchError,
    currency_for_origin,
    dump_watch,
    load_watch,
    parse_watch_text,
)
from .prices import PricePoint
from .fetch import (
    CanaryResult,
    FetchError,
    NoFaresError,
    canary_fetch,
    fetch,
    fetch_day,
)
from .store import Store, StoreError, check_schema
from .alerts import Alert, AlertError, evaluate

__all__ = [
    "CABINS",
    "MODES",
    "SCHEMA_VERSION_FIELD",
    "WATCH_SCHEMA_VERSION",
    "Watch",
    "WatchError",
    "currency_for_origin",
    "dump_watch",
    "load_watch",
    "parse_watch_text",
    "PricePoint",
    "FetchError",
    "NoFaresError",
    "fetch",
    "fetch_day",
    "canary_fetch",
    "CanaryResult",
    "Store",
    "StoreError",
    "check_schema",
    "Alert",
    "AlertError",
    "evaluate",
]

__version__ = "0.1.0"