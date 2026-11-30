"""PricePoint: the one value every layer passes around.

A PricePoint is a single observed cheapest fare for one watch, on one departure
day, in one cabin, at one stop count. That tuple is the store's key, so the
fetch layer's only job is to produce these and every later layer (store, alert,
summary) reads them without knowing where they came from.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass


@dataclass(frozen=True)
class PricePoint:
    watch_id: str
    departure_date: str  # YYYY-MM-DD
    stop_count: int
    cabin: str
    price_cents: int
    currency: str
    captured_at: str  # ISO-8601 UTC
    carrier: str = ""
    return_date: str = ""
    total_duration_minutes: int = 0
    source: str = "google_flights"
    transport: str = "http_json"
    itinerary_id: str = ""

    def key(self) -> tuple[str, str, int, str]:
        """The store key: (watch_id, departure_date, stop_count, cabin)."""
        return (self.watch_id, self.departure_date, self.stop_count, self.cabin)

    def to_row(self) -> tuple:
        return (
            self.watch_id,
            self.departure_date,
            self.stop_count,
            self.cabin,
            self.price_cents,
            self.currency,
            self.captured_at,
            self.carrier,
            self.return_date,
            self.total_duration_minutes,
            self.source,
            self.transport,
            self.itinerary_id,
        )

    @classmethod
    def from_row(cls, row) -> "PricePoint":
        (
            watch_id,
            departure_date,
            stop_count,
            cabin,
            price_cents,
            currency,
            captured_at,
            carrier,
            return_date,
            total_duration_minutes,
            source,
            transport,
            itinerary_id,
        ) = row
        return cls(
            watch_id=watch_id,
            departure_date=departure_date,
            stop_count=int(stop_count),
            cabin=cabin,
            price_cents=int(price_cents),
            currency=currency,
            captured_at=captured_at,
            carrier=carrier or "",
            return_date=return_date or "",
            total_duration_minutes=int(total_duration_minutes or 0),
            source=source or "",
            transport=transport or "",
            itinerary_id=itinerary_id or "",
        )

    def to_dict(self) -> dict:
        return {
            "watch_id": self.watch_id,
            "departure_date": self.departure_date,
            "stop_count": self.stop_count,
            "cabin": self.cabin,
            "price_cents": self.price_cents,
            "currency": self.currency,
            "captured_at": self.captured_at,
            "carrier": self.carrier,
            "return_date": self.return_date,
            "total_duration_minutes": self.total_duration_minutes,
            "source": self.source,
            "transport": self.transport,
            "itinerary_id": self.itinerary_id,
        }


def utcnow_iso() -> str:
    return _dt.datetime.now(_dt.UTC).replace(microsecond=0).isoformat()