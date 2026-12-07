"""One phone call = one CallAgent. Glues NLU -> (optional LLM extraction) -> FSM
-> (optional guarded LLM phrasing) and emits telemetry for every step."""
from __future__ import annotations

import copy
import logging
import re
import time
from datetime import date

from . import confirm, i18n, integrity, pricing
from .fsm import ConciergeFSM, Reply, S
from .llm import LLM
from .telemetry import Hub, mask_phone

log = logging.getLogger("concierge.agent")
LLM_EXTRACT_STATES = {S.DATES, S.GUESTS, S.CHILD_AGES, S.NAME, S.PHONE}
MONEY = {lang: re.compile(pat) for lang, pat in pricing.MONEY_PATTERN.items()}

# Who understood the caller on this turn. Shown on every agent line of the dashboard.
PARSER_RULES = "rules"
PARSER_CLAUDE = "claude + guard"
PARSER_MODEL_ERROR = "rules (model error)"
PARSER_NOTHING_GROUNDED = "rules (claude: nothing grounded)"


def mask_end(end: dict) -> dict:
    """The `end` data as the dashboard may show it: phone numbers masked, also inside the handoff card."""
    out = {k: (mask_phone(v) if k == "phone" else v) for k, v in end.items()}
    if isinstance(out.get("handoff"), dict):
        card = dict(out["handoff"])
        card["collected"] = {k: (mask_phone(v) if k == "phone" else v) for k, v in card.get("collected", {}).items()}
        out["handoff"] = card
    return out


def total_check(spoken_text: str, booking, today: date, lang: str = "en") -> dict:
    """Compare every money amount in the sentence about to be spoken with a FRESH run of the
    price engine on the booking slots. This is a real comparison, done on each quote and
    summary turn: `match` is False if the text has no amount, a different amount, or an
    extra amount. In German and Turkish the amount is written "906,92 US-Dollar" /
    "906,92 ABD doları"; it is compared with the engine total written the same way."""
    fresh = pricing.quote(booking.check_in, booking.check_out, booking.adults, booking.child_ages, today=today)
    spoken = MONEY.get(lang, MONEY["en"]).findall(spoken_text)
    engine = fresh.spoken(lang)
    return {"spoken": spoken, "engine": engine, "match": bool(spoken) and all(a == engine for a in spoken),
            "fingerprint_match": fresh.proof == booking.quote.proof}


class CallAgent:
    def __init__(self, session_id: str, hub: Hub, llm: LLM | None = None, caller_id: str | None = None,
                 today: date | None = None, channel: str = "phone", lang: str = "en"):
        self.sid = session_id
        self.hub = hub
        self.llm = llm
        self.fsm = ConciergeFSM(today=today, caller_id=caller_id, lang=lang)
        self.channel = channel
        self.confirm_task = None        # background send of the confirmation message, when one is sent
        hub.publish(session_id, "call_start", channel=channel, caller=mask_phone(caller_id), state=S.GREETING.value,
                    lang=i18n.code(self.fsm.lang))

    def referee(self) -> dict | None:
        """Run the live referee (integrity.py) on this call so far and publish its verdict."""
        try:
            events = [e for e in self.hub.events if e.get("session") == self.sid]
            v = integrity.live_verdict(events, getattr(self, "last_end", None), self.fsm.today, self.fsm.caller_id)
        except Exception:  # the referee must never break a call
            log.exception("call %s: live referee failed", self.sid)
            return None
        self.hub.publish(self.sid, "integrity", **v)
        return v

    def start(self) -> Reply:
        r = self.fsm.start()
        self.hub.publish(self.sid, "turn", role="agent", text=r.text, state=r.state.value, kind=r.kind,
                         prev_state=S.GREETING.value, lang=r.lang)
        return r

    def interrupt(self, heard: str, duration_ms: int | None = None) -> None:
        info = self.fsm.on_interrupt(heard)
        self.hub.publish(self.sid, "barge_in", heard=heard, duration_ms=duration_ms, **info)

    async def handle(self, text: str, stt_lang: str | None = None, via: str = "speech") -> tuple[Reply, dict]:
        """One caller turn. `stt_lang`: the language tag on the transcript, if any. `via`: "dtmf"
        when `text` is the fixed phrase a key press stands for."""
        t0 = time.perf_counter()
        prev = self.fsm.state
        snapshot = copy.deepcopy(self.fsm)
        reply = self.fsm.step(text, stt_lang=stt_lang, via=via)
        nlu_ms = (time.perf_counter() - t0) * 1000
        llm_meta: list[dict] = []
        parser = PARSER_RULES

        # Deterministic parse failed -> let Claude extract structured slots, validated by code, then replay.
        if reply.kind == "reprompt" and self.llm and self.llm.enabled and prev in LLM_EXTRACT_STATES:
            question = snapshot.last_reply.text if snapshot.last_reply else ""
            slots, meta = await self.llm.extract(prev.value, question, text, self.fsm.today, lang=self.fsm.lang)
            llm_meta.append(meta)
            if meta.get("status") != "ok":
                # The model was needed and failed. The caller hears the normal re-ask; the
                # dashboard and the log say why, so the fallback is never silent.
                parser = PARSER_MODEL_ERROR
                log.warning("call %s: Claude extraction failed (%s) in state %s; re-asking with the rule path.",
                            self.sid, meta.get("status"), prev.value)
            elif slots:
                parser = PARSER_CLAUDE
                self.fsm = snapshot
                reply = self.fsm.step(text, hint=slots, stt_lang=stt_lang, via=via)
            else:
                parser = PARSER_NOTHING_GROUNDED

        # Optional warm rephrasing for unlocked lines only; prices/summaries/card answers are locked.
        spoken = reply.text
        if not reply.locked and self.llm and self.llm.enabled and self.fsm.lang == "en":
            spoken, meta = await self.llm.rephrase(reply.text)
            llm_meta.append(meta)
            reply.text = spoken

        timing = {"nlu_ms": round(nlu_ms, 2), "total_ms": round((time.perf_counter() - t0) * 1000, 1),
                  "llm": llm_meta, "parser": parser,
                  "llm_used": any(m.get("status") == "ok" for m in llm_meta)}
        self.hub.publish(self.sid, "turn", role="caller", text=text, state=prev.value)
        if reply.switched:
            self.hub.publish(self.sid, "language", **reply.switched, name=i18n.NAMES[self.fsm.lang])
        guards = list(reply.guards)
        if any(m.get("dropped") for m in llm_meta):
            guards.append("grounding_guard")        # Claude proposed a value the caller never said
        if any(m.get("rejected") for m in llm_meta):
            guards.append("phrasing_guard")         # Claude's rephrasing added something: original line kept
        ev = {"role": "agent", "text": reply.text, "state": reply.state.value, "prev_state": prev.value,
              "kind": reply.kind, "locked": reply.locked, "lang": reply.lang, "guards": guards, **timing}
        b = self.fsm.b
        ev["slots"] = {"check_in": b.check_in.isoformat() if b.check_in else None,
                       "check_out": b.check_out.isoformat() if b.check_out else None,
                       "adults": b.adults, "children": b.children, "child_ages": b.child_ages,
                       "name": b.name, "phone": mask_phone(b.phone)}
        if self.fsm.b.quote and reply.kind in ("quote", "summary", "close"):
            ev["quote"] = self.fsm.b.quote.to_dict()
        if self.fsm.b.quote and reply.kind in ("quote", "summary"):
            check = total_check(reply.text, b, self.fsm.today, self.fsm.lang)
            ev["total_check"] = check
            timing["total_check"] = check
            if check["match"] and check["fingerprint_match"]:
                ev["guards"].append("price_fingerprint")
            if not check["match"]:
                log.error("call %s: spoken total %s != engine total %s", self.sid, check["spoken"], check["engine"])
        if reply.end:
            ev["end"] = mask_end(reply.end)
            self.last_end = reply.end
        self.hub.publish(self.sid, "turn", **ev)
        self.referee()
        if reply.end and reply.end.get("reason") == "hold_placed" and reply.kind == "close":
            # After the hold: a written summary for the guest (rendered in the dashboard unless
            # live sending is switched on; see confirm.py).
            self.confirm_task = confirm.dispatch(self.hub, self.sid, self.channel, reply.end, self.fsm.lang)
        return reply, timing
