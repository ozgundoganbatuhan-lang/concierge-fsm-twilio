"""Deterministic, rule-based understanding of caller speech (after speech-to-text).

Fast (microseconds) and fully testable. When it can't extract what the
current state needs, the agent may ask the LLM to extract *structured* slots,
which are then validated by the same code paths.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from .hotel import FAQ_CARDS, FaqCard

MONTHS = {m: i + 1 for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"])}
MONTHS.update({"jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8,
               "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12})
WEEKDAYS = {d: i for i, d in enumerate(["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"])}

UNITS = {"zero": 0, "oh": 0, "one": 1, "a": 1, "an": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
         "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
         "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19}
TENS = {"twenty": 20, "thirty": 30}
ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7,
            "eighth": 8, "ninth": 9, "tenth": 10, "eleventh": 11, "twelfth": 12, "thirteenth": 13,
            "fourteenth": 14, "fifteenth": 15, "sixteenth": 16, "seventeenth": 17, "eighteenth": 18,
            "nineteenth": 19, "twentieth": 20, "thirtieth": 30}


def normalize(text: str) -> str:
    t = text.lower().replace("’", "'")
    t = re.sub(r"[^\w\s'/:+-]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def words_to_numbers(text: str) -> str:
    """'twenty first of march for three nights' -> '21 of march for 3 nights'.
    'a'/'an'/'oh' are only converted when followed by a counting noun."""
    toks = normalize(text).split()
    out: list[str] = []
    i = 0
    while i < len(toks):
        w = toks[i]
        nxt = toks[i + 1] if i + 1 < len(toks) else ""
        if w in TENS:
            val = TENS[w]
            if nxt in UNITS and 0 < UNITS[nxt] < 10 and nxt not in ("a", "an", "oh"):
                val += UNITS[nxt]; i += 1
            elif nxt in ORDINALS and ORDINALS[nxt] < 10:
                val += ORDINALS[nxt]; i += 1
            out.append(str(val))
        elif w in ("a", "an"):
            if re.match(r"(night|week|child|kid|baby|infant|toddler|teen|adult|son|daughter|boy|girl|couple|\d+-?year)", nxt):
                out.append("1")
            else:
                out.append(w)
        elif w == "oh":
            out.append(w)
        elif w in UNITS:
            out.append(str(UNITS[w]))
        elif w in ORDINALS:
            out.append(str(ORDINALS[w]))
        else:
            m = re.fullmatch(r"(\d+)(st|nd|rd|th)", w)
            out.append(m.group(1) if m else w)
        i += 1
    return " ".join(out)


# ---------------------------------------------------------------- dates
@dataclass
class DateSlots:
    check_in: date | None = None
    check_out: date | None = None
    nights: int | None = None

    def resolved(self) -> tuple[date, date] | None:
        if self.check_in and self.check_out:
            return self.check_in, self.check_out
        if self.check_in and self.nights:
            return self.check_in, self.check_in + timedelta(days=self.nights)
        return None


def _future(month: int, day: int, today: date) -> date | None:
    for year in (today.year, today.year + 1):
        try:
            d = date(year, month, day)
        except ValueError:
            return None
        if d >= today:
            return d
    return None


def _next_weekday(wd: int, today: date, force_next_week: bool = False) -> date:
    delta = (wd - today.weekday()) % 7
    if force_next_week and delta == 0:
        delta = 7
    return today + timedelta(days=delta)


def parse_dates(text: str, today: date, anchor: date | None = None) -> DateSlots:
    """Extract check-in / check-out / nights. `anchor` is a previously known
    check-in so that '...until the 17th' can be resolved on its own."""
    t = words_to_numbers(text)
    found: list[tuple[int, date]] = []
    month_alt = "|".join(sorted(MONTHS, key=len, reverse=True))

    for m in re.finditer(rf"\b(\d{{4}})-(\d{{1,2}})-(\d{{1,2}})\b", t):
        try:
            found.append((m.start(), date(int(m.group(1)), int(m.group(2)), int(m.group(3)))))
        except ValueError:
            pass
    for m in re.finditer(rf"\b({month_alt})\s+(?:the\s+)?(\d{{1,2}})\b", t):
        d = _future(MONTHS[m.group(1)], int(m.group(2)), today)
        if d: found.append((m.start(), d))
    for m in re.finditer(rf"\b(?:the\s+)?(\d{{1,2}})\s+(?:of\s+)?({month_alt})\b", t):
        d = _future(MONTHS[m.group(2)], int(m.group(1)), today)
        if d and all(abs(p - m.start()) > 3 for p, _ in found): found.append((m.start(), d))
    for m in re.finditer(r"\b(\d{1,2})/(\d{1,2})\b", t):  # US style M/D
        d = _future(int(m.group(1)), int(m.group(2)), today)
        if d: found.append((m.start(), d))
    for m in re.finditer(r"\b(today|tonight)\b", t):
        found.append((m.start(), today))
    for m in re.finditer(r"\btomorrow\b", t):
        found.append((m.start(), today + timedelta(days=1)))
    for m in re.finditer(r"\b(next|this|on)?\s*(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", t):
        found.append((m.start(), _next_weekday(WEEKDAYS[m.group(2)], today, m.group(1) == "next")))
    # Bare "the 17th" -> month of the first date found (or anchor), rolling forward.
    base = min(found)[1] if found else anchor
    if base:
        for m in re.finditer(r"\b(?:the|to|until|till|through|thru)\s+(\d{1,2})\b(?!\s*(?:night|day|week|adult|kid|child|people|guest|year))", t):
            if any(abs(p - m.start()) <= 6 for p, _ in found):
                continue
            day = int(m.group(1))
            if not 1 <= day <= 31:
                continue
            try:
                cand = base.replace(day=day)
            except ValueError:
                continue
            if cand <= base:
                nm = base.month % 12 + 1
                try:
                    cand = date(base.year + (base.month == 12), nm, day)
                except ValueError:
                    continue
            found.append((m.start(), cand))

    found.sort(key=lambda x: x[0])
    uniq: list[date] = []
    for _, d in found:
        if d not in uniq:
            uniq.append(d)

    slots = DateSlots()
    nm = re.search(r"\b(\d{1,2})\s+nights?\b", t)
    wk = re.search(r"\b(\d)\s+weeks?\b", t)
    if nm:
        slots.nights = int(nm.group(1))
    elif wk:
        slots.nights = 7 * int(wk.group(1))
    elif re.search(r"\b(the|this|next) weekend\b", t) and not uniq:
        fri = _next_weekday(4, today, "next weekend" in t)
        uniq = [fri]
        slots.nights = 2
    if re.search(r"\b1 night\b|\bovernight\b|\bjust tonight\b", t) and not slots.nights:
        slots.nights = 1

    if anchor and uniq and not slots.nights and len(uniq) == 1 and uniq[0] > anchor \
            and re.search(r"\b(until|till|to|through|thru|out|leave|leaving|depart)\b", t):
        slots.check_in, slots.check_out = anchor, uniq[0]
        return slots
    if uniq:
        slots.check_in = uniq[0]
    if len(uniq) >= 2 and uniq[1] > uniq[0]:
        slots.check_out = uniq[1]
    return slots


# ---------------------------------------------------------------- guests
@dataclass
class GuestSlots:
    adults: int | None = None
    children: int | None = None
    child_ages: list[int] = field(default_factory=list)


CHILD_WORDS = r"(?:kids?|children|child|sons?|daughters?|boys?|girls?|little ones?|toddlers?|teens?|teenagers?)"


def parse_guests(text: str) -> GuestSlots:
    t = words_to_numbers(text)
    # Speech-to-text homophone: "to adults" / "too adults" is "two adults".
    t = re.sub(r"\b(?:to|too)\s+(?=(?:adults?|grown ?ups?|grownups)\b)", "2 ", t)
    g = GuestSlots()
    if m := re.search(r"\b(\d{1,2})\s+(?:adults?|grown ?ups?|grownups)\b", t):
        g.adults = int(m.group(1))
    elif re.search(r"\b(just|only) (me|myself|1)\b|\bmyself\b|\balone\b|\bsolo\b|\bon my own\b", t):
        g.adults = 1
    elif re.search(r"\b(me (and|plus|with) (my|the) (wife|husband|partner|girlfriend|boyfriend|friend|missus|hubby)|me and my|"
                   r"my (wife|husband|partner|girlfriend|boyfriend|friend) and (i|me)|1 couple|a couple|two of us|2 of us)\b", t):
        g.adults = 2
    elif m := re.search(r"\b(\d{1,2})\s+(?:people|persons|guests|of us)\b", t):
        g.adults = int(m.group(1))  # may be corrected below if children are mentioned

    ages: list[int] = []
    # "a 7 year old", "7-year-old", "7 years old"
    for m in re.finditer(r"\b(\d{1,2})[\s-]*(?:years?|yrs?)[\s-]*olds?\b", t):
        ages.append(int(m.group(1)))
    # "aged 5 and 9", "ages 4, 6 and 11", "age 3", "they're like 6 and 9"
    if m := re.search(r"\b(?:aged?|ages|they're|they are|theyre)\s+(?:like\s+|about\s+|around\s+)?((?:\d{1,2}(?:\s*(?:,|and|&)\s*|\s+)?)+)", t):
        ages = [int(x) for x in re.findall(r"\d{1,2}", m.group(1))] or ages
    # "she's 7", "he is 10", "who is 5"
    for m in re.finditer(r"\b(?:she|he|who)(?:'s| is)\s+(\d{1,2})\b(?!\s*(?:night|adult|people))", t):
        ages.append(int(m.group(1)))
    for _ in re.finditer(r"\b(?:1 |a )?(?:baby|infant|newborn)\b", t):
        ages.append(0)
    g.child_ages = [a for a in ages if 0 <= a <= 17]

    if re.search(rf"\bno {CHILD_WORDS}\b|\bwithout {CHILD_WORDS}\b|\bjust adults\b|\bonly adults\b", t):
        g.children = 0
        g.child_ages = []
    elif m := re.search(rf"\b(\d{{1,2}})\s+{CHILD_WORDS}\b", t):
        g.children = int(m.group(1))
    elif re.search(r"\b(?:my|our|the|with|plus|and) (?:son|daughter|boy|girl|child|kid|baby|toddler|teen|teenager)\b", t):
        g.children = max(1, len(g.child_ages))  # singular child mentioned
    if g.child_ages and (g.children is None or g.children < len(g.child_ages)):
        g.children = len(g.child_ages)
    # "4 people including 2 kids"
    if g.adults and g.children and re.search(r"\b(people|persons|guests|of us)\b", t) and \
            not re.search(r"\badults?\b", t) and re.search(r"\bincluding\b", t):
        g.adults = max(1, g.adults - g.children)
    return g


def parse_ages(text: str) -> list[int]:
    t = words_to_numbers(text)
    ages = [int(x) for x in re.findall(r"\b(\d{1,2})\b", t)]
    if re.search(r"\b(baby|infant|newborn)\b", t):
        ages.append(0)
    return [a for a in ages if 0 <= a <= 17]


# ---------------------------------------------------------------- name / phone
NOT_NAMES = {"yes", "no", "yeah", "yep", "nope", "sure", "ok", "okay", "hello", "hi", "um", "uh", "the", "it",
             "is", "my", "name", "thanks", "thank", "you", "please", "sorry", "what", "wait", "hold", "on",
             "and", "a", "i", "am", "im", "call", "me", "booking", "room", "price", "hmm", "well", "so"}


def parse_name(text: str, strict: bool = False) -> str | None:
    t = normalize(text)
    m = re.search(r"\b(?:my name is|my name's|name is|name's|this is|it's|it is|i am|i'm|im|call me|under)\s+([a-z' -]{2,40})", t)
    cand = m.group(1) if m else ("" if strict else t)
    cand = re.split(r"\b(?:and|my number|phone|number|thanks|thank you|please)\b", cand)[0]
    words = [w for w in re.findall(r"[a-z][a-z'-]*", cand) if w not in NOT_NAMES]
    if not words or len(words) > 3:
        return None
    return " ".join(w.capitalize() for w in words)


PHONE_WORDS = {"zero": "0", "oh": "0", "o": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
               "six": "6", "seven": "7", "eight": "8", "nine": "9"}


def parse_phone(text: str, caller_id: str | None = None) -> str | None:
    t = normalize(text)
    if caller_id and re.search(r"\b(this|same|current) (number|phone|one)\b|\bcalling from\b|\bcaller id\b|\bthis one\b", t):
        return caller_id
    digits: list[str] = []
    toks = t.split()
    i = 0
    while i < len(toks):
        w = toks[i]
        rep = 2 if w == "double" else 3 if w == "triple" else 1
        if rep > 1 and i + 1 < len(toks):
            i += 1; w = toks[i]
        if w == "plus" and not digits:
            digits.append("+")
        elif w in PHONE_WORDS:
            digits.extend(PHONE_WORDS[w] * rep)
        elif re.fullmatch(r"\+?[\d-]+", w):
            if w.startswith("+") and not digits:
                digits.append("+")
            digits.extend(ch * rep for ch in w if ch.isdigit())
        i += 1
    s = "".join(digits)
    n = len(s.lstrip("+"))
    return s if 7 <= n <= 15 else None


def spell_phone(p: str) -> str:
    """'+15551234567' -> '+1 555 123 4567' read in digit groups."""
    plus = p.startswith("+")
    d = p.lstrip("+")
    if plus and len(d) == 11 and d[0] == "1":
        groups = ["1", d[1:4], d[4:7], d[7:]]
    elif len(d) == 10:
        groups = [d[:3], d[3:6], d[6:]]
    else:
        groups = [d[i:i + 3] for i in range(0, len(d), 3)]
    out = ", ".join(" ".join(g) for g in groups)
    return ("plus " if plus else "") + out


# ---------------------------------------------------------------- intents
def is_yes(text: str) -> bool:
    t = normalize(text)
    return bool(re.search(r"\b(yes|yeah|yep|yup|sure|correct|right|that's right|sounds good|perfect|please do|go ahead|absolutely|ok|okay|confirm|book it|hold it|do it)\b", t)) \
        and not is_no(text)


def is_no(text: str) -> bool:
    t = normalize(text)
    return bool(re.search(r"\b(no|nope|nah|not quite|not right|wrong|incorrect|change|actually)\b", t))


def wants_exit(text: str) -> bool:
    t = normalize(text)
    return bool(re.search(
        r"\b(not interested|no thanks|no thank you|never ?mind|goodbye|good bye|bye|stop calling|i'?ll call back|"
        r"call (you )?back later|that's all|that is all|hang up|don't want|do not want)\b", t))


def wants_human(text: str) -> bool:
    t = normalize(text)
    # The re-ask offers "Or say 'front desk' and I'll connect you": those two words alone are enough.
    if re.fullmatch(r"(?:the )?(?:front desk|reception|operator)(?: please)?", t):
        return True
    return bool(re.search(r"\b(human|real person|a person|operator|agent|front desk|reception|manager|staff)\b", t)) \
        and bool(re.search(r"\b(speak|talk|transfer|connect|put me|get me|want|need)\b", t))


def wants_repeat(text: str) -> bool:
    t = normalize(text)
    return bool(re.search(r"\b(repeat|say that again|come again|pardon|what did you say|sorry what|didn't catch|missed that)\b", t))


def match_faq(text: str) -> FaqCard | None:
    t = " " + normalize(text) + " "
    best, score = None, 0
    for card in FAQ_CARDS:
        s = sum(1 for k in card.keywords if re.search(rf"\b{re.escape(k)}\b", t))
        if s > score:
            best, score = card, s
    if not best:
        return None
    questiony = bool(re.search(r"\b(do you|is there|are there|can i|can we|what|when|where|how|does|is it|any)\b", t)) or "?" in text
    return best if (questiony or score >= 2) else None


def looks_like_question(text: str) -> bool:
    t = normalize(text)
    return "?" in text or bool(re.match(r"(do|does|is|are|can|could|what|when|where|how|why|will|would)\b", t))


def asks_price(text: str) -> bool:
    return bool(re.search(r"\b(price|cost|how much|rate|rates|charge)\b", normalize(text)))
