"""The fact card for a FICTIONAL hotel.

Everything the agent is allowed to say about the property lives here.
If a fact is not on this card, the agent does not say it.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

HOTEL_NAME = "The Lantern Bay Inn"
AGENT_NAME = "Mira"
CURRENCY = "USD"


@dataclass(frozen=True)
class RoomType:
    code: str
    name: str
    max_guests: int  # everyone counts, including infants
    weekday_rate: Decimal  # Sun-Thu nights
    weekend_rate: Decimal  # Fri-Sat nights


ROOMS: dict[str, RoomType] = {
    "DBL": RoomType("DBL", "Harbour View Double", 2, Decimal("149.00"), Decimal("179.00")),
    "LOFT": RoomType("LOFT", "Family Loft", 5, Decimal("219.00"), Decimal("259.00")),
}

# Month -> season multiplier on the room rate (deterministic, published on the card).
SEASON_MULTIPLIER: dict[int, Decimal] = {
    1: Decimal("0.90"), 2: Decimal("0.90"), 3: Decimal("1.00"), 4: Decimal("1.00"),
    5: Decimal("1.10"), 6: Decimal("1.25"), 7: Decimal("1.25"), 8: Decimal("1.25"),
    9: Decimal("1.10"), 10: Decimal("1.00"), 11: Decimal("0.90"), 12: Decimal("1.00"),
}

INCLUDED_ADULTS = 2
EXTRA_ADULT_FEE = Decimal("35.00")       # per extra adult (13+) per night
CHILD_FEE = Decimal("18.00")              # per child aged 4-12 per night (breakfast incl.)
FREE_CHILD_MAX_AGE = 3                   # 0-3 stays free
CHILD_MAX_AGE = 12                       # 13+ counts as adult
LONG_STAY_NIGHTS = 7
LONG_STAY_DISCOUNT = Decimal("0.10")      # 10% off room charges for 7+ nights
OCCUPANCY_TAX_RATE = Decimal("0.12")      # on room + guest fees
CITY_TAX_PER_ADULT_NIGHT = Decimal("3.50")  # untaxed, adults only
MAX_NIGHTS = 21
MAX_BOOKING_DAYS_AHEAD = 365


@dataclass(frozen=True)
class FaqCard:
    key: str
    keywords: tuple[str, ...]
    answer: str


FAQ_CARDS: tuple[FaqCard, ...] = (
    FaqCard("checkin", ("check in", "check-in", "checkin", "check out", "check-out", "checkout", "arrive", "arrival time"),
            "Check-in is from 3 PM and check-out is by 11 AM."),
    FaqCard("parking", ("parking", "park", "car", "garage"),
            "We have free on-site parking for one car per room."),
    FaqCard("pets", ("pet", "pets", "dog", "dogs", "cat", "cats"),
            "Dogs under 20 kilograms are welcome for 25 dollars per stay. Other pets are not allowed."),
    FaqCard("breakfast", ("breakfast", "food", "restaurant", "meal", "dinner"),
            "Breakfast is served from 7 to 10 AM and is included for every guest."),
    FaqCard("wifi", ("wifi", "wi-fi", "internet", "wireless"),
            "Wi-Fi is free throughout the inn."),
    FaqCard("cancellation", ("cancel", "cancellation", "refund", "change my booking"),
            "You can cancel free of charge up to 48 hours before arrival. After that, the first night is charged."),
    FaqCard("pool", ("pool", "swim", "swimming", "spa", "gym"),
            "We have a heated outdoor pool open from May to September. There is no spa or gym."),
    FaqCard("location", ("where are you", "address", "located", "location", "beach", "downtown"),
            "We are at 12 Harbour Road, a two minute walk from the beach."),
    FaqCard("shuttle", ("shuttle", "airport", "transfer", "pick up", "pickup"),
            "We do not run an airport shuttle. A taxi from the airport takes about 25 minutes."),
    FaqCard("accessibility", ("wheelchair", "accessible", "accessibility", "elevator", "lift", "stairs"),
            "The Harbour View Doubles are on the ground floor with step-free access. The Family Lofts are upstairs with no elevator."),
)

FALLBACK_UNKNOWN = ("That is not on my information card, so I won't guess. "
                    "I can note it for the front desk to confirm when they call you back.")
