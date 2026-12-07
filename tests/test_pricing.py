from datetime import date
from decimal import Decimal

import pytest

from concierge.pricing import QuoteError, fmt_usd, quote

TODAY = date(2026, 12, 3)


def amounts(q):
    return {l.label.split(":")[0]: l.amount for l in q.lines}


def test_family_loft_weekend_march_exact_total():
    # Fri+Sat weekend (259) + Sun weekday (219) = 737; child 7 -> 3*18 = 54
    # tax 12% of 791 = 94.92; city tax 2 adults * 3 nights * 3.50 = 21
    q = quote(date(2027, 3, 12), date(2027, 3, 15), 2, [7], today=TODAY)
    assert q.room_code == "LOFT"
    assert q.total == Decimal("906.92")
    assert q.total_spoken == "$906.92"


def test_double_two_adults_weeknights_december():
    # Mon 2026-12-07, Tue: 2 * 149 * 1.00 = 298; tax 35.76; city 14 -> 347.76
    q = quote(date(2026, 12, 7), date(2026, 12, 9), 2, [], today=TODAY)
    assert q.room_code == "DBL"
    assert q.total == Decimal("347.76")


def test_infant_free_and_teen_counts_as_adult():
    # 1 adult + infant (0) + teen (15): teen pays as adult -> paying adults 2, no extra-adult fee
    q = quote(date(2027, 4, 5), date(2027, 4, 6), 1, [0, 15], today=TODAY)
    labels = " ".join(l.label for l in q.lines)
    assert "Child 4-12" not in labels
    assert "Extra guest" not in labels
    assert "City tax: 2 guest(s)" in labels


def test_extra_adult_fee_and_seasonal_multiplier():
    # July (x1.25), Wed night LOFT 219*1.25 = 273.75; 3 adults -> 1 extra 35
    q = quote(date(2027, 7, 7), date(2027, 7, 8), 3, [], today=TODAY)
    a = amounts(q)
    assert q.lines[0].amount == Decimal("273.75")
    assert a["Extra guest 13+"] == Decimal("35.00")
    assert q.total == money_sum(q)


def money_sum(q):
    return sum((l.amount for l in q.lines), Decimal("0"))


def test_long_stay_discount_applies_at_seven_nights():
    q = quote(date(2027, 3, 1), date(2027, 3, 8), 2, [], today=TODAY)
    assert any("Long-stay discount" in l.label and l.amount < 0 for l in q.lines)
    q6 = quote(date(2027, 3, 1), date(2027, 3, 7), 2, [], today=TODAY)
    assert not any("Long-stay" in l.label for l in q6.lines)


def test_proof_is_deterministic_and_input_sensitive():
    a = quote(date(2027, 3, 12), date(2027, 3, 15), 2, [7], today=TODAY)
    b = quote(date(2027, 3, 12), date(2027, 3, 15), 2, [7], today=TODAY)
    c = quote(date(2027, 3, 12), date(2027, 3, 15), 2, [8], today=TODAY)
    assert a.proof == b.proof and a.proof != c.proof


@pytest.mark.parametrize("args", [
    (date(2026, 12, 1), date(2026, 12, 2), 2, []),     # past
    (date(2027, 3, 5), date(2027, 3, 5), 2, []),       # zero nights
    (date(2027, 3, 1), date(2027, 3, 30), 2, []),      # too long
    (date(2027, 3, 1), date(2027, 3, 2), 4, [5, 6]),   # 6 guests > largest room
    (date(2027, 3, 1), date(2027, 3, 2), 0, []),       # no adult
])
def test_invalid_quotes_raise(args):
    with pytest.raises(QuoteError):
        quote(*args, today=TODAY)


def test_fmt_usd():
    assert fmt_usd(Decimal("412")) == "$412"
    assert fmt_usd(Decimal("1234.5")) == "$1,234.50"
