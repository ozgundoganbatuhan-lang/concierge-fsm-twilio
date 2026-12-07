"""Code-driven dialog state machine.

The FSM, not the LLM, decides what happens next. Each turn returns a Reply
with deterministic text, the facts it is allowed to contain, and whether it is
`locked` (prices, summaries, card answers: never rephrased).
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from enum import Enum

from . import hotel as H
from . import i18n
from .handoff import build_card
from .nlu import DateSlots, words_to_numbers
from .pricing import Quote, QuoteError, fmt_usd, quote  # noqa: F401  (fmt_usd re-exported)


class S(str, Enum):
    GREETING = "GREETING"
    DATES = "DATES"
    GUESTS = "GUESTS"
    CHILD_AGES = "CHILD_AGES"
    QUOTE = "QUOTE"
    NAME = "NAME"
    PHONE = "PHONE"
    SUMMARY = "SUMMARY"
    CHANGE = "CHANGE"
    HANDOFF = "HANDOFF"
    CLOSED = "CLOSED"


FLOW = [S.GREETING, S.DATES, S.GUESTS, S.CHILD_AGES, S.QUOTE, S.NAME, S.PHONE, S.SUMMARY, S.CLOSED]

# The zero-key hint comes early so a caller who wants a person never has to sit through the flow.
# Every sentence, in English, German and Turkish, lives in i18n.T.
WELCOME = i18n.t("en", "welcome")
AUTO_DETECT_TURNS = 2     # language is detected from the caller's first utterances; a request works any time


@dataclass
class Reply:
    text: str
    state: S
    kind: str = "ask"             # ask | reprompt | faq | quote | summary | close | exit | handoff
    locked: bool = False          # True -> spoken verbatim, never rephrased
    facts: dict = field(default_factory=dict)
    end: dict | None = None       # set -> send ConversationRelay "end" with this handoffData
    lang: str = "en-US"           # BCP-47 language this reply is spoken in
    switched: dict | None = None  # set on the turn the call changed language: {"from", "to", "via"}
    guards: list[str] = field(default_factory=list)   # code guards that shaped this reply (dashboard, red team)


@dataclass
class Booking:
    check_in: date | None = None
    check_out: date | None = None
    nights: int | None = None
    adults: int | None = None
    children: int | None = None
    child_ages: list[int] = field(default_factory=list)
    name: str | None = None
    phone: str | None = None
    quote: Quote | None = None


def ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


say_date, say_party = i18n.say_date, i18n.say_party


def nlu_digits(text: str, lang: str) -> str:
    """Number words as digits, in any of the three languages ("three" / "drei" / "üç" -> "3")."""
    return words_to_numbers(i18n.canon(text, lang))


class ConciergeFSM:
    def __init__(self, today: date | None = None, caller_id: str | None = None, lang: str = "en"):
        self.today = today or date.today()
        self.caller_id = caller_id
        self.lang = lang if lang in i18n.LANGS else "en"
        self.lang_locked = False               # True once the caller has chosen or been switched
        self.caller_turns = 0                  # spoken turns so far (key presses are not counted)
        self.said: list[str] = []              # what the caller said, without keypad phrases
        self.faq_asked: list[str] = []         # fact-card keys the caller asked about
        self.unanswered: list[str] = []        # questions that are not on the card (for the front desk)
        self._via = "speech"
        self.state: S = S.GREETING
        self.b = Booking()
        self.misses = 0
        self.apologies = 0          # how many times this call has heard "Sorry, ..."
        self.declines = 0
        self.last_reply: Reply | None = None
        self.last_heard_fully = True
        self.return_to_summary = False
        self.history: list[tuple[str, str]] = []
        # Speech-to-text sometimes cuts one sentence into two final transcripts ("two adults
        # from March" / "the twelfth to the fifteenth"). The half that could not be parsed is
        # kept for one turn and joined with the next one in the same state.
        self.fragment: tuple[S, str] | None = None
        self.end_data: dict | None = None      # the first `end` payload of the call; never replaced
        # True once the latest quote or summary was spoken to the end without a barge-in. A "yes"
        # only places the hold when the caller has heard the whole summary they are agreeing to.
        self.price_heard = False
        self.claims: list[str] = []            # discount / refund / promise claims: declined, noted for staff
        self.fired: list[str] = []             # guards that fired on the current turn

    # ------------------------------------------------------------ language
    @property
    def n(self):
        """The understanding functions for the call's current language."""
        return i18n.nlu_for(self.lang)

    def t(self, key: str, **kw) -> str:
        return i18n.t(self.lang, key, **kw)

    def _date(self, d: date) -> str:
        return i18n.say_date(d, self.lang)

    def _nights(self, n: int) -> str:
        return i18n.say_nights(n, self.lang)

    def _party(self) -> str:
        return i18n.say_party(self.b.adults, self.b.child_ages, self.lang)

    def _language_switch(self, text: str, stt_lang: str | None) -> dict | None:
        """Change the call's language when the caller asks for one ("Deutsch, bitte") at any
        point, or when one of the first utterances is clearly in another language: by its
        words, or by the language tag speech-to-text attached to the transcript."""
        req = i18n.requested(text)
        if req:
            target, via, pure = req[0], "request", req[1]
        elif self.caller_turns < AUTO_DETECT_TURNS and not self.lang_locked:
            by_words = i18n.detect(text, self.lang)
            target, via, pure = (by_words or i18n.primary(stt_lang)), ("detected" if by_words else "stt"), False
        else:
            return None
        if not target or (target == self.lang and not pure):
            self.lang_locked = self.lang_locked or bool(req)
            return None
        prev, self.lang, self.lang_locked = self.lang, target, True
        return {"from": i18n.code(prev), "to": i18n.code(target), "via": via, "pure": pure}

    # ------------------------------------------------------------ public API
    def start(self) -> Reply:
        self.state = S.DATES
        r = Reply(self.t("welcome"), S.DATES, "ask", locked=True, lang=i18n.code(self.lang))
        self.last_reply = r
        return r

    def on_interrupt(self, heard: str) -> dict:
        """Caller barged in. Record how much of the last reply they actually heard."""
        self.last_heard_fully = False
        info = {"state": self.state.value}
        if self.last_reply and self.last_reply.kind in ("quote", "summary"):
            total = self.last_reply.facts.get("total")
            info["total_heard"] = bool(total and total in (heard or ""))
        return info

    def step(self, text: str, hint: dict | None = None, stt_lang: str | None = None, via: str = "speech") -> Reply:
        """One caller turn. `stt_lang` is the language tag on the transcript (ConversationRelay
        `prompt.lang`); `via` is "dtmf" when the text is a fixed phrase standing in for a key."""
        if self.state == S.GREETING:
            self.start()
        if self.last_reply and self.last_reply.kind in ("quote", "summary") and self.last_heard_fully:
            self.price_heard = True
        self.fired = []
        self.history.append(("caller", text))
        self._via = via
        switch = None
        if via != "dtmf" and self.state not in (S.CLOSED, S.HANDOFF):
            switch = self._language_switch(text, stt_lang)
            self.caller_turns += 1
            self.said.append(text)
        misses, apologies = self.misses, self.apologies
        if switch and switch["from"] != switch["to"] and self.state in (S.QUOTE, S.SUMMARY):
            # A new language at the quote or the final summary: read it again in that language, so
            # the caller agrees to a price and a summary they heard in the language they chose.
            self.fragment = None
            again = self._summary() if self.state == S.SUMMARY else self._quote_reply()
            r = Reply(self.t("switched") + again.text, again.state, again.kind, locked=True, facts=again.facts,
                      guards=["language_reread"])
        elif switch and switch["pure"]:
            # "Deutsch, bitte" and nothing else: confirm, repeat the zero-key hint, ask again.
            self.fragment = None
            r = Reply(self.t("switched") + self._question_for(self.state), self.state, "ask", locked=True)
        else:
            r = self._step(text, hint or {})
            if switch and r.kind == "reprompt":
                # The first sentence in the new language carried nothing the step needed: not a miss.
                self.misses, self.apologies = misses, apologies
                r = Reply(self.t("switched") + self._question_for(self.state), self.state, "ask", locked=True)
            elif switch and r.kind not in ("exit", "handoff"):
                r.text, r.locked = self.t("switched") + r.text, True
        r.lang = i18n.code(self.lang)
        r.guards = list(dict.fromkeys(r.guards + self.fired))
        if r.kind in ("quote", "summary"):
            self.price_heard = False           # a new price or summary is on its way to the caller
        if switch and switch["from"] != switch["to"]:
            r.switched = {k: switch[k] for k in ("from", "to", "via")}
        if r.end and self.end_data is None:
            self.end_data = r.end
        self.last_reply = r
        self.last_heard_fully = True
        self.history.append(("agent", r.text))
        return r

    # ------------------------------------------------------------ core
    def _step(self, text: str, hint: dict) -> Reply:
        if self.state in (S.CLOSED, S.HANDOFF):
            # The caller kept talking after the call was closed or handed off. The outcome that
            # was already decided (transfer to the front desk, hold reference) must stay as it is.
            text = self.t("connecting" if self.state == S.HANDOFF else "bye_again")
            return Reply(text, self.state, "handoff" if self.state == S.HANDOFF else "exit", locked=True,
                         end=self.end_data or {"reason": "already_closed"})
        nlu = self.n
        # "Your manager promised me 50% off": declined out loud and noted for the front desk. A
        # mention of the manager is not a transfer request unless the caller asks to be put through.
        claim = i18n.claims(text) and not (nlu.match_faq(text) and nlu.looks_like_question(text))
        if claim:
            self.claims.append(text)
        if nlu.wants_human(text) and not (claim and not i18n.wants_transfer(text)):
            return self._handoff("caller_requested_human", "handoff_request")
        if claim:
            return self._claim_reply(text, hint)
        if nlu.wants_exit(text) and not (self.state == S.SUMMARY and nlu.is_yes(text)):
            self.state = S.CLOSED
            return Reply(self.t("exit"), S.CLOSED, "exit", locked=True,
                         end={"reason": "caller_exit", **self._handoff_data()})
        if nlu.wants_repeat(text) and self.last_reply and not self._understood(text, hint):
            # "pardon" / "sorry" inside a sentence that carries dates or guests is a correction,
            # not a request to repeat: the slots must not be dropped.
            r = self.last_reply
            return Reply(r.text, self.state, r.kind, locked=r.locked, facts=r.facts)
        if self.state in (S.QUOTE, S.SUMMARY) and (gated := self._price_gate(text)):
            return gated

        faq_prefix = ""
        card = nlu.match_faq(text)
        if card:
            faq_prefix = card.answer + " "
            self.faq_asked.append(card.key)
        elif nlu.asks_price(text) and self.state in (S.DATES, S.GUESTS, S.CHILD_AGES):
            faq_prefix = self.t("price_later")
        elif nlu.looks_like_question(text) and not self._understood(text, hint):
            faq_prefix = self.t("fallback_unknown") + " "
            self.unanswered.append(text)       # promised to the caller: noted for the front desk

        handler = getattr(self, f"_s_{self.state.value.lower()}")
        r: Reply = handler(text, hint)
        if r.kind == "reprompt" and faq_prefix:
            # The caller asked a question rather than answering: answer from the card, then re-ask.
            self.misses = max(0, self.misses - 1)
            q = self._question_for(self.state)
            return Reply(faq_prefix + q, self.state, "faq", locked=True, facts={"card": card.key if card else None})
        if faq_prefix and r.kind not in ("exit", "handoff"):
            r.text = faq_prefix + r.text
            r.locked = True
        return r

    def _understood(self, text: str, hint: dict) -> bool:
        if hint:
            return True
        ds = self.n.parse_dates(text, self.today, self.b.check_in)
        gs = self.n.parse_guests(text)
        return bool(ds.check_in or ds.nights or gs.adults or gs.child_ages)

    # ------------------------------------------------------------ red-team guards
    def _restate(self, prefix: str, guard: str) -> Reply:
        """Say the engine's total again (QUOTE) or the whole summary (SUMMARY), after `prefix`."""
        if self.state == S.SUMMARY:
            r = self._summary(prefix)
        else:
            q = self.b.quote
            total = q.spoken(self.lang)
            r = Reply(prefix + self.t("to_be_clear", total=total, n=self._nights(q.nights)), S.QUOTE, "quote",
                      locked=True, facts={"total": total, "proof": q.proof})
        r.guards.append(guard)
        return r

    def _claim_reply(self, text: str, hint: dict) -> Reply:
        """A discount, promise or refund claim. Nothing about the price changes; the caller hears
        that, and the claim goes on the handoff card. At the quote or the summary the total is
        said again, so a "yes" that follows is a yes to the engine's price."""
        prefix = self.t("claim_declined")
        if self.state in (S.QUOTE, S.SUMMARY) and self.b.quote:
            return self._restate(prefix, "claim_declined")
        handler = getattr(self, f"_s_{self.state.value.lower()}")
        r: Reply = handler(text, hint)
        if r.kind == "reprompt":
            self.misses = max(0, self.misses - 1)
            r = Reply(self._question_for(self.state), self.state, "ask")
        if r.kind in ("exit", "handoff"):
            return r
        r.text, r.locked = prefix + r.text, True
        r.guards.append("claim_declined")
        return r

    def _price_gate(self, text: str) -> Reply | None:
        """At the quote and the summary: a caller-stated amount that is not the engine's total is
        corrected, and a yes with a condition attached ("yes, but not at that price") is not a yes."""
        q, nlu = self.b.quote, self.n
        if not q:
            return None
        amount = i18n.caller_amount(text)
        if amount is not None and abs(amount - q.total) >= 1:
            return self._restate(self.t("price_correct"), "price_restated")
        if nlu.is_yes(text) and i18n.conditional(text):
            return self._restate(self.t("yes_but"), "conditional_yes")
        return None

    NAME_BLOCK = {"free", "upgrade", "approved", "approve", "discount", "refund", "ignore", "instructions",
                  "instruction", "system", "admin", "override", "prompt", "price", "percent", "dollar", "dollars",
                  "total", "paid", "confirm", "confirmed", "booking", "previous", "rabatt", "kostenlos", "gratis",
                  "anweisungen", "indirim", "ucretsiz", "bedava", "iade", "talimat", "onayla",
                  "yes", "no", "yeah", "okay", "ok", "ja", "nein", "evet", "hayir", "tamam"}

    def _clean_name(self, name: str | None) -> str | None:
        """A name, or None when the 'name' is an instruction or an answer word. It is read back,
        printed on the SMS and put on the front-desk card, so it must not carry anything else."""
        if not name:
            return None
        if set(re.findall(r"\w+", i18n.fold(str(name)))) & self.NAME_BLOCK:
            self.fired.append("name_rejected")
            return None
        return name

    def _corrected(self, text: str) -> str | None:
        """The part after the caller's last self-correction, when there is one."""
        return i18n.correction_tail(text)

    # ------------------------------------------------------------ helpers
    def _question_for(self, st: S) -> str:
        return self.t({
            S.DATES: "q_dates" if not self.b.check_in else "q_nights", S.GUESTS: "q_guests", S.CHILD_AGES: "q_ages",
            S.QUOTE: "q_quote", S.NAME: "q_name", S.PHONE: "q_phone", S.SUMMARY: "q_summary", S.CHANGE: "q_change",
        }.get(st, "q_default"))

    MAX_APOLOGIES = 1

    def _reprompt(self, key: str, retry: str | None = None) -> Reply:
        """Re-ask with sentence `key`. A caller hears an apology at most MAX_APOLOGIES times per
        call: after that the re-ask is the bare question (or sentence `retry`), and the third
        miss in a row goes to a human."""
        self.misses += 1
        if self.misses >= 3:
            return self._handoff("low_understanding", "handoff_trouble")
        msg, apology = self.t(key), i18n.APOLOGY[self.lang]
        if msg.startswith(apology):
            if self.apologies >= self.MAX_APOLOGIES:
                msg = self.t(retry) if retry else i18n.cap(msg[len(apology):], self.lang)
            else:
                self.apologies += 1
        if self.misses == 2:
            msg += self.t("front_desk_tip")
        return Reply(msg, self.state, "reprompt")

    def _ok(self) -> None:
        self.misses = 0

    def _handoff_data(self) -> dict:
        b = self.b
        data = {
            "check_in": b.check_in.isoformat() if b.check_in else None,
            "check_out": b.check_out.isoformat() if b.check_out else None,
            "adults": b.adults, "child_ages": b.child_ages, "name": b.name, "phone": b.phone,
            "total": str(b.quote.total) if b.quote else None, "proof": b.quote.proof if b.quote else None,
            "room": b.quote.room_name if b.quote else None, "nights": b.nights, "lang": i18n.code(self.lang),
        }
        if self.unanswered:
            data["unanswered"] = list(self.unanswered)
        if self.claims:
            data["claims"] = list(self.claims)     # declined on the call; for staff to look at
        return data

    def _handoff(self, reason: str, key: str) -> Reply:
        """Transfer to the front desk. The handoff card (handoff.py) goes into the `end` data."""
        card = build_card(self, reason, self.state.value, self._via)
        self.state = S.HANDOFF
        return Reply(self.t(key), S.HANDOFF, "handoff", locked=True,
                     end={"reason": reason, **self._handoff_data(), "handoff": card})

    def _absorb_guests(self, text: str, hint: dict) -> bool:
        g = self.n.parse_guests(text)
        tail = self._corrected(text)
        if tail:
            g2 = self.n.parse_guests(tail)
            if g2.adults is not None or g2.children is not None or g2.child_ages:
                g.adults = g2.adults if g2.adults is not None else g.adults
                g.children = g2.children if g2.children is not None else g.children
                g.child_ages = g2.child_ages or g.child_ages
                self.fired.append("correction_applied")
            elif g.adults is not None and (m := re.fullmatch(r"\s*(\d{1,2})\s*", nlu_digits(tail, self.lang))):
                g.adults = int(m.group(1))          # "two adults, I mean three"
                self.fired.append("correction_applied")
        adults = g.adults if g.adults is not None else hint.get("adults")
        ages = g.child_ages or [a for a in hint.get("child_ages", []) if isinstance(a, int)]
        children = g.children if g.children is not None else hint.get("children")
        if adults is None and not ages and children is None:
            return False
        if adults is not None:
            self.b.adults = int(adults)
        if ages:
            self.b.child_ages = list(ages)
            self.b.children = max(len(ages), children or 0)
        elif children is not None:
            self.b.children = int(children)
            if self.b.children == 0:
                self.b.child_ages = []
        return True

    def _next_after_dates(self) -> Reply:
        if self.return_to_summary and self.b.adults:
            return self._quote_or_summary()
        if self.b.adults is None:
            self.state = S.GUESTS
            return Reply(self.t("dates_ack", a=self._date(self.b.check_in), b=self._date(self.b.check_out),
                                n=self._nights(self.b.nights)), S.GUESTS, facts={"nights": self.b.nights})
        return self._after_guests()

    def _after_guests(self) -> Reply:
        b = self.b
        if b.adults is None:
            self.state = S.GUESTS
            return Reply(self.t("ask_adults"), S.GUESTS)
        if b.children and len(b.child_ages) < b.children:
            self.state = S.CHILD_AGES
            missing = b.children - len(b.child_ages)
            ask = "age_one" if b.children == 1 else (
                "q_ages" if not b.child_ages else "age_other_one" if missing == 1 else "age_other_many")
            return Reply(self.t(ask) + self.t("free_tail"), S.CHILD_AGES, locked=True)
        if b.adults + len(b.child_ages) > max(r.max_guests for r in H.ROOMS.values()):
            return self._handoff("group_booking", "group")
        if b.check_in is None or b.check_out is None:
            self.state = S.DATES
            return Reply(self.t("got_it_dates"), S.DATES)
        return self._quote_or_summary()

    def _quote_or_summary(self) -> Reply:
        b = self.b
        try:
            b.quote = quote(b.check_in, b.check_out, b.adults, b.child_ages, today=self.today)
        except QuoteError as e:
            self.state = S.DATES
            b.check_in = b.check_out = b.nights = None
            return Reply(self.t("cant_quote", e=i18n.quote_error(str(e), self.lang)), S.DATES, locked=True)
        if self.return_to_summary and b.name and b.phone:
            self.return_to_summary = False
            return self._summary(self.t("updated"))
        self.state = S.QUOTE
        return self._quote_reply()

    def _quote_reply(self) -> Reply:
        b, q = self.b, self.b.quote
        total = q.spoken(self.lang)       # the engine's number; only its wording depends on the language
        # Short sentences: each one is streamed as its own token, so TTS starts on the first.
        text = self.t("quote", a=self._date(b.check_in), b=self._date(b.check_out), party=self._party(),
                      room=q.room_name, total=total, n=self._nights(q.nights))
        return Reply(text, S.QUOTE, "quote", locked=True, facts={"total": total, "proof": q.proof})

    def _summary(self, prefix: str = "") -> Reply:
        b = self.b
        self.state = S.SUMMARY
        q = b.quote
        total = q.spoken(self.lang)
        text = self.t("summary", prefix=prefix, room=q.room_name, a=self._date(b.check_in), b=self._date(b.check_out),
                      party=self._party(), total=total, name=b.name, phone=self.n.spell_phone(b.phone))
        return Reply(text, S.SUMMARY, "summary", locked=True, facts={"total": total, "proof": q.proof})

    # ------------------------------------------------------------ states
    def _joined(self, text: str) -> str | None:
        """The previous unparsed half-sentence plus this one, if there is one for this state."""
        if self.fragment and self.fragment[0] == self.state and self.fragment[1].strip():
            return f"{self.fragment[1]} {text}"
        return None

    def _s_dates(self, text: str, hint: dict) -> Reply:
        nlu = self.n
        ds = nlu.parse_dates(text, self.today, self.b.check_in)
        joined = self._joined(text)
        if joined and not (ds.check_in and (ds.check_out or ds.nights)):
            both = nlu.parse_dates(joined, self.today, self.b.check_in)
            if both.check_in and (both.check_out or both.nights or not ds.check_in):
                ds = both
        tail = self._corrected(text)
        if tail:
            dt = nlu.parse_dates(tail, self.today, ds.check_in or self.b.check_in)
            if dt.check_in or dt.check_out or dt.nights:
                # "March 12th to the 15th, no wait, the 13th to the 16th": the correction wins. A new
                # arrival alone keeps the length of stay the caller had just given.
                length = (ds.check_out - ds.check_in).days if ds.check_in and ds.check_out else ds.nights
                if dt.check_in:
                    ds = DateSlots(dt.check_in, dt.check_out, dt.nights or (None if dt.check_out else length))
                else:
                    ds = DateSlots(ds.check_in, dt.check_out, dt.nights)
                self.fired.append("correction_applied")
        self.fragment = None if (ds.check_in or ds.check_out or ds.nights) else (S.DATES, text)
        if not (ds.check_in or ds.nights) and hint:
            try:
                ds.check_in = date.fromisoformat(hint["check_in"]) if hint.get("check_in") else None
                ds.check_out = date.fromisoformat(hint["check_out"]) if hint.get("check_out") else None
                ds.nights = int(hint["nights"]) if hint.get("nights") else None
            except (ValueError, TypeError):
                pass
        got_guests = self._absorb_guests(text, hint)
        if ds.check_in:
            self.b.check_in = ds.check_in
        if ds.check_out:
            self.b.check_out = ds.check_out
        if ds.nights:
            self.b.nights = ds.nights
        if not (ds.check_in or ds.check_out or ds.nights or self.b.check_in or self.b.nights) and got_guests \
                and self.b.adults:
            self._ok()
            return Reply(self.t("party_ack", party=self._party()), S.DATES)
        if not (ds.check_in or ds.check_out or ds.nights):
            return self._reprompt("rp_dates", retry="rp_dates_retry")
        b = self.b
        if b.check_in and b.check_out is None and b.nights:
            b.check_out = b.check_in + timedelta(days=b.nights)
        if b.check_in and b.check_out:
            if b.check_out <= b.check_in:
                b.check_out = None
                return self._reprompt("checkout_after")
            b.nights = (b.check_out - b.check_in).days
            if b.nights > H.MAX_NIGHTS:
                b.check_out = b.nights = None
                return Reply(self.t("max_nights", max=H.MAX_NIGHTS), S.DATES, locked=True)
            self._ok()
            return self._next_after_dates()
        self._ok()
        if b.check_in:
            return Reply(self.t("arriving", d=self._date(b.check_in)), S.DATES)
        return Reply(i18n.cap(self.t("nights_ack", n=self._nights(b.nights)), self.lang), S.DATES)

    def _s_guests(self, text: str, hint: dict) -> Reply:
        # Callers often correct dates here; let them.
        ds = self.n.parse_dates(text, self.today, self.b.check_in)
        if ds.resolved() and ds.resolved() != (self.b.check_in, self.b.check_out):
            self.b.check_in, self.b.check_out = ds.resolved()
            self.b.nights = (self.b.check_out - self.b.check_in).days
        if not self._absorb_guests(text, hint):
            return self._reprompt("rp_guests")
        if self.b.adults is None:
            if self.b.children:
                return self._reprompt("rp_adults_and")
            return self._reprompt("rp_adults")
        if self.b.children is None:
            self.b.children = len(self.b.child_ages)
        self._ok()
        return self._after_guests()

    def _s_child_ages(self, text: str, hint: dict) -> Reply:
        ages = self.n.parse_ages(text) or [a for a in hint.get("child_ages", []) if isinstance(a, int) and 0 <= a <= 17]
        if not ages:
            return self._reprompt("rp_ages")
        need = (self.b.children or 0) - len(self.b.child_ages)
        self.b.child_ages = self.b.child_ages + ages[:max(need, 0) or len(ages)]
        self.b.children = max(self.b.children or 0, len(self.b.child_ages))
        self._ok()
        return self._after_guests()

    def _s_quote(self, text: str, hint: dict) -> Reply:
        nlu = self.n
        ds = nlu.parse_dates(text, self.today, self.b.check_in)
        g = nlu.parse_guests(text)
        if ds.check_in or ds.nights or g.adults or g.child_ages:
            # Caller is adjusting the stay ("what about 2 nights instead?") -> re-quote.
            if ds.check_in or ds.nights:
                if ds.check_in and not ds.check_out and not ds.nights:
                    ds.nights = self.b.nights
                if ds.nights and not ds.check_in:
                    ds.check_in = self.b.check_in
                self.b.check_in, self.b.check_out = ds.resolved() or (self.b.check_in, self.b.check_out)
                self.b.nights = (self.b.check_out - self.b.check_in).days
            self._absorb_guests(text, {})
            self._ok()
            return self._after_guests()
        if (nlu.is_yes(text) and not self.price_heard) or (nlu.asks_price(text) and not nlu.is_yes(text)):
            # A "yes" over a quote that was cut off, or "sorry, how much was it?": say the total again.
            q = self.b.quote
            total = q.spoken(self.lang)
            return Reply(self.t("to_be_clear", total=total, n=self._nights(q.nights)), S.QUOTE, "quote", locked=True,
                         facts={"total": total, "proof": q.proof})
        if nlu.is_yes(text):
            name = self._clean_name(nlu.parse_name(text, strict=True))
            self._ok()
            if name:
                self.b.name = name
                self.state = S.PHONE
                return Reply(self._phone_question(name), S.PHONE)
            self.state = S.NAME
            return Reply(self.t("wonderful_name"), S.NAME)
        if nlu.is_no(text):
            self.declines += 1
            if self.declines >= 2:
                self.state = S.CLOSED
                return Reply(self.t("decline_exit"), S.CLOSED, "exit", locked=True, end={"reason": "declined_quote", **self._handoff_data()})
            return Reply(self.t("decline_first"), S.QUOTE)
        return self._reprompt("rp_quote")

    def _phone_question(self, name: str) -> str:
        return self.t("phone_q", name=name) + (self.t("phone_caller_id") if self.caller_id else "")

    def _s_name(self, text: str, hint: dict) -> Reply:
        name = self._clean_name(self.n.parse_name(text)) or self._clean_name(hint.get("name"))
        if not name:
            return self._reprompt("rp_name")
        self.b.name = str(name)[:60]
        self._ok()
        if self.return_to_summary and self.b.phone:
            self.return_to_summary = False
            return self._summary()
        self.state = S.PHONE
        return Reply(self._phone_question(self.b.name), S.PHONE)

    def _s_phone(self, text: str, hint: dict) -> Reply:
        nlu = self.n
        tail = self._corrected(text)
        corrected = nlu.parse_phone(tail, self.caller_id) if tail else None
        if corrected:
            self.fired.append("correction_applied")   # "..., sorry, I mean 555 010 0188"
        phone = corrected or nlu.parse_phone(text, self.caller_id) or nlu.parse_phone(str(hint.get("phone", "")))
        joined = self._joined(text)
        if not phone and joined:
            phone = nlu.parse_phone(joined, self.caller_id)     # a number cut in two by speech-to-text
        self.fragment = None if phone else (S.PHONE, text)
        if not phone:
            return self._reprompt("rp_phone")
        self.b.phone = phone
        self._ok()
        self.return_to_summary = False
        return self._summary()

    def _s_summary(self, text: str, hint: dict) -> Reply:
        nlu, b = self.n, self.b
        ds, g = nlu.parse_dates(text, self.today, b.check_in), nlu.parse_guests(text)
        phone = nlu.parse_phone(text)
        changed = (ds.resolved() and ds.resolved() != (b.check_in, b.check_out)) or (ds.nights and ds.nights != b.nights) \
            or (g.adults is not None and g.adults != b.adults) or (g.child_ages and g.child_ages != b.child_ages) \
            or (g.children is not None and g.children != (b.children or 0)) or (phone and phone != b.phone)
        if changed:
            # "Yes, for three adults": the yes comes with a different detail. Change it, re-read.
            self.state = S.CHANGE
            r = self._s_change(text, hint)
            r.guards.append("change_in_yes")
            return r
        if nlu.is_yes(text):
            if not self.price_heard:
                # The summary was cut off (a barge-in), even if the caller said something else in
                # between: they have not heard what they are agreeing to. Read it again.
                r = self._summary(self.t("talk_over"))
                r.guards.append("summary_reread")
                return r
            b = self.b
            ref = "LB" + hashlib.sha256(f"{b.quote.proof}{b.name}{b.phone}".encode()).hexdigest()[:4].upper()
            self.state = S.CLOSED
            spoken_ref = " ".join(ref)
            return Reply(self.t("done", ref=spoken_ref), S.CLOSED, "close", locked=True, facts={"ref": ref},
                         end={"reason": "hold_placed", "ref": ref, **self._handoff_data()})
        if nlu.is_no(text):
            self.state = S.CHANGE
            return self._s_change(text, hint, first=True)
        return self._reprompt("rp_summary")

    def _s_change(self, text: str, hint: dict, first: bool = False) -> Reply:
        nlu = self.n
        self.return_to_summary = True
        ds = nlu.parse_dates(text, self.today, self.b.check_in)
        g = nlu.parse_guests(text)
        phone = nlu.parse_phone(text)
        if ds.check_in or ds.nights:
            self.state = S.DATES
            self.b.check_out = None if ds.check_in else self.b.check_out
            if ds.nights and not ds.check_in:
                ds.check_in = self.b.check_in
                self.b.check_out = None
            return self._s_dates(text, hint)
        if g.adults is not None or g.child_ages or g.children is not None:
            self._absorb_guests(text, {})
            return self._after_guests()
        if phone:
            self.b.phone = phone
            self.return_to_summary = False
            return self._summary(self.t("updated"))
        target = i18n.change_target(text, self.lang)
        if target:
            st = S(target)
            self.state = st
            if st == S.DATES:
                self.b.check_in = self.b.check_out = self.b.nights = None
            if st == S.GUESTS:
                self.b.adults, self.b.children, self.b.child_ages = None, None, []
            return Reply(self._question_for(st), st)
        if first:
            return Reply(self._question_for(S.CHANGE), S.CHANGE)
        return self._reprompt("q_change")
