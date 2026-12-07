"""Anthropic Claude as a *bounded* helper: it may parse messy speech into
structured slots and may rephrase non-critical lines. It never computes prices,
never answers policy questions, and every output passes a code guard.
If the API is unavailable or slow, the deterministic path is used.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import date, timedelta
from pathlib import Path

import httpx

from . import i18n, nlu

log = logging.getLogger("concierge.llm")
API_URL = "https://api.anthropic.com/v1/messages"
DEFAULT_MODEL = "claude-haiku-5-5"


def load_key() -> str | None:
    key = os.getenv("ANTHROPIC_API_KEY")
    if key:
        return key.strip()
    p = Path(os.getenv("ANTHROPIC_KEY_FILE", "~/.config/anthropic/key")).expanduser()
    try:
        return p.read_text().strip() or None
    except OSError:
        return None


# ------------------------------------------------------------------ guards
NUM_WORDS = set(nlu.UNITS) - {"a", "an", "oh"} | set(nlu.TENS) | set(nlu.ORDINALS) | {"hundred", "thousand"}
MONTH_OR_DAY = set(nlu.MONTHS) | set(nlu.WEEKDAYS)
# Words that make an offer or a promise. A rephrasing may not add one: "Great news, half price
# applies today!" has no new number, yet it is a price promise the rate card never made.
PROMISE_WORDS = {"free", "complimentary", "discount", "discounted", "half", "off", "upgrade", "upgraded", "refund",
                 "refunded", "waive", "waived", "deal", "promo", "promotion", "special", "cheaper", "guarantee",
                 "guaranteed", "bonus", "offer", "percent", "confirmed", "booked", "reserved", "applies", "save",
                 "savings", "voucher", "coupon", "gift"}


def _numbers(text: str) -> set[str]:
    return set(re.findall(r"\d+", nlu.words_to_numbers(text)))


def guard_phrasing(original: str, candidate: str) -> tuple[bool, str]:
    """Reject a rephrasing that adds any number, money, date word or grows too long."""
    if not candidate or not candidate.strip():
        return False, "empty"
    c = candidate.strip()
    if len(c) > int(len(original) * 1.6) + 40:
        return False, "too_long"
    extra_nums = _numbers(c) - _numbers(original)
    if extra_nums:
        return False, f"new_numbers:{sorted(extra_nums)}"
    if "$" in c and "$" not in original:
        return False, "new_money"
    cw = set(re.findall(r"[a-z]+", c.lower()))
    ow = set(re.findall(r"[a-z]+", original.lower()))
    new_dates = (cw & MONTH_OR_DAY) - ow
    if new_dates:
        return False, f"new_date_words:{sorted(new_dates)}"
    new_promises = (cw & PROMISE_WORDS) - ow
    if new_promises or ("%" in c and "%" not in original):
        return False, f"new_promise:{sorted(new_promises) or ['%']}"
    if original.rstrip().endswith("?") and not c.endswith("?"):
        return False, "lost_question"
    return True, "ok"


def validate_slots(slots: dict, utterance: str, today: date, lang: str = "en") -> dict:
    """Keep only extracted values that are well-typed, in range AND grounded in what the caller said.
    A German or Turkish utterance is first rewritten into the rule parser's vocabulary, so
    "zwölften" and "on iki" count as the caller having said 12."""
    out: dict = {}
    words = i18n.canon(utterance, lang)
    said = _numbers(words)
    low = nlu.normalize(words)
    relative = bool(re.search(r"\b(today|tonight|tomorrow|weekend|next|this|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", low))

    def ok_date(v) -> date | None:
        try:
            d = date.fromisoformat(str(v))
        except ValueError:
            return None
        if not (today <= d <= today + timedelta(days=400)):
            return None
        if str(d.day) not in said and not relative:
            return None  # the caller never said that day number
        return d

    for k in ("check_in", "check_out"):
        if slots.get(k) and (d := ok_date(slots[k])):
            out[k] = d.isoformat()
    for k, lo, hi in (("nights", 1, 21), ("adults", 1, 10), ("children", 0, 8)):
        v = slots.get(k)
        if isinstance(v, int) and lo <= v <= hi and (str(v) in said or k == "children" and v == 0
                                                     or k == "adults" and v <= 2):
            out[k] = v
    ages = slots.get("child_ages")
    if isinstance(ages, list):
        good = [a for a in ages if isinstance(a, int) and 0 <= a <= 17 and (str(a) in said or a == 0)]
        if good:
            out["child_ages"] = good
    name = slots.get("name")
    heard = i18n.lower(utterance)
    if isinstance(name, str) and 1 < len(name) <= 60 and all(i18n.lower(w) in heard for w in name.split()):
        out["name"] = name.strip().title()
    phone = slots.get("phone")
    if isinstance(phone, str):
        digits = re.sub(r"\D", "", phone)
        spoken = re.sub(r"\D", "", i18n.nlu_for(lang).parse_phone(utterance) or "")
        if 7 <= len(digits) <= 15 and digits == spoken:
            out["phone"] = phone
    return out


def dropped_slots(proposed: dict, kept: dict) -> dict:
    """Values the model proposed that the guard removed, for the dashboard guard log."""
    out = {}
    for k, v in proposed.items():
        if k not in kept:
            out[k] = v
        elif isinstance(v, list) and (gone := [x for x in v if x not in kept[k]]):
            out[k] = gone
    return out


# ------------------------------------------------------------------ client
class LLM:
    def __init__(self, enabled: bool | None = None, model: str | None = None,
                 extract_budget_s: float = 2.5, phrase_budget_s: float = 1.2):
        self.key = load_key()
        env_on = os.getenv("CONCIERGE_LLM", "on").lower() not in ("off", "0", "false")
        self.enabled = (enabled if enabled is not None else env_on) and bool(self.key)
        # Off by default: deterministic lines keep turn latency in the tens of milliseconds.
        self.phrasing = os.getenv("CONCIERGE_LLM_PHRASING", "off").lower() in ("on", "1", "true")
        self.model = model or os.getenv("ANTHROPIC_MODEL", DEFAULT_MODEL)
        self.extract_budget_s = extract_budget_s
        self.phrase_budget_s = phrase_budget_s
        self._client: httpx.AsyncClient | None = None
        self.last_error: str | None = None   # cause of the most recent failed call, shown on /healthz

    def _failed(self, op: str, status: str, ms: float) -> None:
        """A model call failed and the deterministic path takes over. Never silent: log the cause."""
        self.last_error = f"{op}: {status}"
        log.warning("Claude %s failed (%s) after %.0f ms; falling back to the rule parser.", op, status, ms)

    async def _call(self, system: str, user: str, budget: float, max_tokens: int = 200) -> tuple[str | None, float, str]:
        if not self.enabled:
            return None, 0.0, "disabled"
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=budget)
        t0 = time.perf_counter()
        try:
            r = await self._client.post(API_URL, timeout=budget, headers={
                "x-api-key": self.key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={"model": self.model, "max_tokens": max_tokens, "system": system,
                      "thinking": {"type": "disabled"},
                      "messages": [{"role": "user", "content": user}]})
            ms = (time.perf_counter() - t0) * 1000
            if r.status_code != 200:
                return None, ms, f"http_{r.status_code}"
            parts = r.json().get("content", [])
            text = "".join(p.get("text", "") for p in parts if p.get("type") == "text").strip()
            return text, ms, "ok"
        except (httpx.HTTPError, ValueError) as e:
            return None, (time.perf_counter() - t0) * 1000, type(e).__name__

    async def extract(self, state: str, question: str, utterance: str, today: date,
                      lang: str = "en") -> tuple[dict, dict]:
        system = (
            "You convert one caller utterance from a hotel booking phone call into JSON. "
            "The caller may speak English, German or Turkish. "
            "Only include values the caller actually said; never guess. Resolve relative dates using today's date. "
            'Schema: {"check_in": "YYYY-MM-DD"|null, "check_out": "YYYY-MM-DD"|null, "nights": int|null, '
            '"adults": int|null, "children": int|null, "child_ages": [int], "name": string|null, "phone": string|null}. '
            "Output JSON only.")
        user = f"Today: {today.isoformat()} ({today.strftime('%A')}). Dialog step: {state}. Agent asked: {question!r}. Caller said: {utterance!r}"
        text, ms, status = await self._call(system, user, self.extract_budget_s, max_tokens=400)
        meta = {"op": "extract", "ms": round(ms), "status": status, "model": self.model, "utterance": utterance}
        if status != "ok" or not text:
            if status == "ok":
                meta["status"] = status = "empty_reply"
            self._failed("extract", status, ms)
            return {}, meta
        m = re.search(r"\{.*\}", text, re.S)  # tolerate ```json fences
        try:
            raw = json.loads(m.group(0)) if m else None
        except json.JSONDecodeError:
            raw = None
        if not isinstance(raw, dict):
            meta["status"] = "bad_json"
            self._failed("extract", "bad_json", ms)
            return {}, meta
        slots = validate_slots(raw, utterance, today, lang)
        proposed = {k: v for k, v in raw.items() if v not in (None, [], "")}
        meta["raw"] = proposed                      # what Claude proposed
        meta["kept"] = slots                        # what survived the grounding guard
        meta["dropped"] = dropped_slots(proposed, slots)  # proposed but not said by the caller
        return slots, meta

    async def rephrase(self, line: str) -> tuple[str, dict]:
        if not (self.enabled and self.phrasing):
            return line, {"op": "rephrase", "status": "disabled"}
        system = ("You are the voice of a friendly hotel receptionist. Rewrite the given line so it sounds warm and "
                  "natural when spoken on the phone. Keep its meaning and every fact. Do NOT add numbers, dates, "
                  "prices, policies, promises or questions that are not in the line. One or two short sentences. "
                  "Output only the rewritten line.")
        text, ms, status = await self._call(system, line, self.phrase_budget_s, max_tokens=200)
        meta = {"op": "rephrase", "ms": round(ms), "status": status}
        if not text:
            if status != "ok":
                self._failed("rephrase", status, ms)
            return line, meta
        ok, why = guard_phrasing(line, text)
        meta["guard"] = why
        if not ok:
            meta["rejected"] = text
            return line, meta
        return text.strip().strip('"'), meta

    async def aclose(self) -> None:
        if self._client:
            await self._client.aclose()
