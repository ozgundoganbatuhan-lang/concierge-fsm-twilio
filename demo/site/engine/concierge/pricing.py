"""Deterministic price engine. The LLM never touches these numbers.

Every quote carries its line items and a SHA-256 "proof" over the inputs and
outputs, so the dashboard (and a judge) can verify what was spoken.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from . import hotel as H

CENT = Decimal("0.01")


def money(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_HALF_UP)


def fmt_usd(x: Decimal) -> str:
    """Speech-friendly: '$1,234.50' or '$412' when there are no cents."""
    x = money(x)
    if x == x.to_integral_value():
        return f"${int(x):,}"
    return f"${x:,.2f}"


# How the engine's total is written for each language. The number itself never changes:
# the hotel charges in US dollars, so German and Turkish callers hear the same dollar amount
# with their own decimal comma and currency word.
MONEY_SUFFIX = {"de": " US-Dollar", "tr": " ABD doları"}
MONEY_PATTERN = {"en": r"\$\d[\d,]*(?:\.\d{2})?", "de": r"\d[\d.]*(?:,\d{2})?\sUS-Dollar",
                 "tr": r"\d[\d.]*(?:,\d{2})?\sABD doları"}


def fmt_money(x: Decimal, lang: str = "en") -> str:
    """'$1,234.50' in English; '1.234,50 US-Dollar' in German; '1.234,50 ABD doları' in Turkish."""
    if lang not in MONEY_SUFFIX:
        return fmt_usd(x)
    x = money(x)
    s = f"{int(x):,}" if x == x.to_integral_value() else f"{x:,.2f}"
    return s.translate(str.maketrans(",.", ".,")) + MONEY_SUFFIX[lang]


class QuoteError(ValueError):
    pass


@dataclass
class QuoteLine:
    label: str
    amount: Decimal


@dataclass
class Quote:
    room_code: str
    room_name: str
    check_in: date
    check_out: date
    nights: int
    adults: int
    child_ages: list[int]
    lines: list[QuoteLine] = field(default_factory=list)
    total: Decimal = Decimal("0")
    proof: str = ""

    @property
    def total_spoken(self) -> str:
        return fmt_usd(self.total)

    def spoken(self, lang: str = "en") -> str:
        """The total as it is spoken in `lang`. Wording only: the amount is `self.total`."""
        return fmt_money(self.total, lang)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["check_in"] = self.check_in.isoformat()
        d["check_out"] = self.check_out.isoformat()
        d["total"] = str(self.total)
        d["lines"] = [{"label": l.label, "amount": str(l.amount)} for l in self.lines]
        d["total_spoken"] = self.total_spoken
        return d


def choose_room(adults: int, child_ages: list[int]) -> H.RoomType:
    guests = adults + len(child_ages)
    for room in sorted(H.ROOMS.values(), key=lambda r: r.max_guests):
        if guests <= room.max_guests:
            return room
    raise QuoteError(f"party of {guests} exceeds largest room")


def is_weekend_night(d: date) -> bool:
    return d.weekday() in (4, 5)  # Friday and Saturday nights


def quote(check_in: date, check_out: date, adults: int, child_ages: list[int] | None = None,
          today: date | None = None) -> Quote:
    child_ages = list(child_ages or [])
    today = today or date.today()
    nights = (check_out - check_in).days
    if adults < 1:
        raise QuoteError("at least one adult required")
    if any(a < 0 or a > 17 for a in child_ages):
        raise QuoteError("child ages must be 0-17")
    if nights < 1:
        raise QuoteError("check-out must be after check-in")
    if nights > H.MAX_NIGHTS:
        raise QuoteError("stay too long")
    if check_in < today:
        raise QuoteError("check-in in the past")
    if (check_in - today).days > H.MAX_BOOKING_DAYS_AHEAD:
        raise QuoteError("too far ahead")

    # Teens (13-17) are charged as adults.
    paying_adults = adults + sum(1 for a in child_ages if a > H.CHILD_MAX_AGE)
    fee_children = sum(1 for a in child_ages if H.FREE_CHILD_MAX_AGE < a <= H.CHILD_MAX_AGE)
    room = choose_room(adults, child_ages)

    room_total = Decimal("0")
    weekday_n = weekend_n = 0
    for i in range(nights):
        night = check_in + timedelta(days=i)
        base = room.weekend_rate if is_weekend_night(night) else room.weekday_rate
        room_total += money(base * H.SEASON_MULTIPLIER[night.month])
        if is_weekend_night(night):
            weekend_n += 1
        else:
            weekday_n += 1

    lines: list[QuoteLine] = [QuoteLine(
        f"{room.name}: {weekday_n} weeknight(s) + {weekend_n} weekend night(s), seasonal rate", money(room_total))]
    if nights >= H.LONG_STAY_NIGHTS:
        disc = -money(room_total * H.LONG_STAY_DISCOUNT)
        lines.append(QuoteLine(f"Long-stay discount {int(H.LONG_STAY_DISCOUNT * 100)}%", disc))
    extra_adults = max(0, paying_adults - H.INCLUDED_ADULTS)
    if extra_adults:
        lines.append(QuoteLine(f"Extra guest 13+: {extra_adults} x {nights} night(s)",
                               money(H.EXTRA_ADULT_FEE * extra_adults * nights)))
    if fee_children:
        lines.append(QuoteLine(f"Child 4-12: {fee_children} x {nights} night(s)",
                               money(H.CHILD_FEE * fee_children * nights)))
    taxable = sum((l.amount for l in lines), Decimal("0"))
    lines.append(QuoteLine(f"Occupancy tax {int(H.OCCUPANCY_TAX_RATE * 100)}%", money(taxable * H.OCCUPANCY_TAX_RATE)))
    lines.append(QuoteLine(f"City tax: {paying_adults} guest(s) 13+ x {nights} night(s)",
                           money(H.CITY_TAX_PER_ADULT_NIGHT * paying_adults * nights)))
    total = money(sum((l.amount for l in lines), Decimal("0")))

    q = Quote(room.code, room.name, check_in, check_out, nights, adults, child_ages, lines, total)
    payload = json.dumps({k: v for k, v in q.to_dict().items() if k != "proof"}, sort_keys=True)
    q.proof = hashlib.sha256(payload.encode()).hexdigest()[:16]
    return q
