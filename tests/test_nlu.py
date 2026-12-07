from datetime import date

import pytest

from concierge import nlu

TODAY = date(2026, 12, 3)  # a Thursday


@pytest.mark.parametrize("text,ci,co,nights", [
    ("March 12th to the 15th", date(2027, 3, 12), date(2027, 3, 15), None),
    ("from the fourteenth of february for three nights", date(2027, 2, 14), None, 3),
    ("2027-05-01 to 2027-05-04", date(2027, 5, 1), date(2027, 5, 4), None),
    ("tomorrow for two nights", date(2026, 12, 4), None, 2),
    ("friday for a week", date(2026, 12, 4), None, 7),
    ("this weekend", date(2026, 12, 4), None, 2),
    ("december twenty first until december twenty third", date(2026, 12, 21), date(2026, 12, 23), None),
])
def test_parse_dates(text, ci, co, nights):
    d = nlu.parse_dates(text, TODAY)
    assert d.check_in == ci
    assert d.check_out == co
    assert d.nights == nights


def test_parse_dates_with_anchor_for_checkout_only():
    d = nlu.parse_dates("until the 20th", TODAY, anchor=date(2027, 3, 14))
    assert (d.check_in, d.check_out) == (date(2027, 3, 14), date(2027, 3, 20))


def test_past_month_rolls_to_next_year():
    assert nlu.parse_dates("November 2nd for one night", TODAY).check_in == date(2027, 11, 2)


@pytest.mark.parametrize("text,adults,ages", [
    ("two adults and two kids aged 5 and 9", 2, [5, 9]),
    ("just me", 1, []),
    ("me and my wife", 2, []),
    ("two adults and a seven year old", 2, [7]),
    ("three adults, no kids", 3, []),
    ("2 adults and a baby", 2, [0]),
])
def test_parse_guests(text, adults, ages):
    g = nlu.parse_guests(text)
    assert g.adults == adults
    assert g.child_ages == ages


def test_children_count_without_ages():
    g = nlu.parse_guests("two adults and three children")
    assert (g.adults, g.children, g.child_ages) == (2, 3, [])


@pytest.mark.parametrize("text,expected", [
    ("five five five, two zero one, four four seven seven", "5552014477"),
    ("it's 555 867 5309", "5558675309"),
    ("double five five oh one two three four five six", "5550123456"),
    ("plus 44 20 7946 0958", "+442079460958"),
])
def test_parse_phone(text, expected):
    assert nlu.parse_phone(text) == expected


def test_phone_uses_caller_id_on_request():
    assert nlu.parse_phone("use the number I'm calling from", caller_id="+15550100999") == "+15550100999"
    assert nlu.parse_phone("five five five") is None  # too short, never guessed


@pytest.mark.parametrize("text,name", [
    ("my name is Priya Raman", "Priya Raman"),
    ("it's alex morgan", "Alex Morgan"),
    ("Jordan", "Jordan"),
    ("yes", None),
])
def test_parse_name(text, name):
    assert nlu.parse_name(text) == name


def test_intents():
    assert nlu.wants_exit("no thanks, I'm not interested")
    assert nlu.wants_human("can I talk to a real person")
    assert not nlu.wants_human("a room for two people please")
    assert nlu.is_yes("yes please") and not nlu.is_yes("no")
    assert nlu.match_faq("do you have parking?").key == "parking"
    assert nlu.match_faq("two adults") is None
