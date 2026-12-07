"""The front-desk handoff card: what a member of staff needs when a call is transferred.

Built by code from the state machine, never by a model: why the call is coming over, what
the caller wants, every field collected so far, what is still missing, and the one question
that is still open. It is written in English for staff whatever language the caller spoke,
and it says which language that was. The card travels in the ConversationRelay `end`
message as part of `handoffData` (a JSON string), which Twilio passes to the <Connect>
action URL as `HandoffData`.
"""
from __future__ import annotations

from . import i18n
from .pricing import fmt_usd

REASON_TEXT = {
    "caller_requested_human": "Caller asked for a person",
    "low_understanding": "Agent could not understand the caller three times in a row",
    "group_booking": "Party is larger than the largest room",
}
STAGE_TEXT = {"DATES": "dates", "GUESTS": "guests", "CHILD_AGES": "child ages", "QUOTE": "quote",
              "NAME": "name", "PHONE": "phone number", "SUMMARY": "final summary", "CHANGE": "change request"}
# What the agent was waiting for in each state, in staff English.
PENDING = {
    "DATES": "Which dates the caller wants to stay", "GUESTS": "How many adults and children",
    "CHILD_AGES": "The children's ages", "QUOTE": "Whether to hold the quoted price",
    "NAME": "The name for the hold", "PHONE": "A phone number to call back",
    "SUMMARY": "Final yes to place the hold", "CHANGE": "Which detail the caller wants to change",
}


def build_card(fsm, reason: str, stage: str, via: str = "speech") -> dict:
    b, q = fsm.b, fsm.b.quote
    collected = {
        "check_in": b.check_in.isoformat() if b.check_in else None,
        "check_out": b.check_out.isoformat() if b.check_out else None,
        "nights": b.nights, "adults": b.adults, "children": b.children, "child_ages": list(b.child_ages),
        "room": q.room_name if q else None, "total": str(q.total) if q else None, "currency": "USD" if q else None,
        "name": b.name, "phone": b.phone,
    }
    needed = [("dates", b.check_in and b.check_out), ("guests", b.adults is not None),
              ("child ages", not b.children or len(b.child_ages) >= b.children), ("name", b.name), ("phone", b.phone)]
    missing = [label for label, have in needed if not have]

    if q:
        intent = "Book a room: quote given, hold not placed"
    elif b.check_in or b.adults is not None:
        intent = "Book a room: details incomplete"
    elif fsm.unanswered or fsm.faq_asked:
        intent = "Information request before booking"
    else:
        intent = "Speak to the front desk (no booking details given)"

    if fsm.unanswered:
        open_question = f"Caller asked: “{fsm.unanswered[-1]}” (not on the fact card, not answered)"
    else:
        open_question = f"Agent was waiting for: {PENDING.get(stage, 'the next answer')}"

    trigger = "pressed 0" if via == "dtmf" and reason == "caller_requested_human" else REASON_TEXT.get(reason, reason)
    lang_name = i18n.NAMES[fsm.lang]
    parts = [f"{lang_name}-speaking caller, {trigger.lower() if trigger != 'pressed 0' else trigger} "
             f"at the {STAGE_TEXT.get(stage, stage.lower())} step."]
    stay = []
    if q:
        stay.append(q.room_name)
    if b.check_in and b.check_out:
        stay.append(f"{b.check_in.isoformat()} to {b.check_out.isoformat()} ({b.nights} night{'s' if b.nights != 1 else ''})")
    if b.adults is not None:
        kids = f" + {len(b.child_ages)} child{'ren' if len(b.child_ages) != 1 else ''} ({', '.join(map(str, b.child_ages))})" \
            if b.child_ages else ""
        stay.append(f"{b.adults} adult{'s' if b.adults != 1 else ''}{kids}")
    if stay:
        parts.append("Wants: " + ", ".join(stay) + ".")
    if q:
        parts.append(f"Quoted {fmt_usd(q.total)}, not held.")
    if missing:
        parts.append("Still needed: " + ", ".join(missing) + ".")
    parts.append(open_question + ".")
    if getattr(fsm, "claims", None):
        parts.append(f"Caller claimed a discount, promise or refund (declined, not applied): “{fsm.claims[-1]}”.")
    return {
        "version": 1, "reason": reason, "trigger": trigger, "stage": stage,
        "language": i18n.code(fsm.lang), "language_name": lang_name,
        "caller_intent": intent, "collected": collected, "missing": missing,
        "open_question": open_question, "asked_about": list(dict.fromkeys(fsm.faq_asked)),
        "unanswered": list(fsm.unanswered), "last_caller_words": fsm.said[-1] if fsm.said else None,
        "claims": list(getattr(fsm, "claims", [])),
        "summary": " ".join(parts),      # no phone number in the one-line summary: it is shown on screens
    }
