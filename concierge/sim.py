"""Talk to the agent in your terminal, no phone needed.

    python -m concierge.sim                 # interactive
    python -m concierge.sim --script demo   # built-in scripted demo call
    python -m concierge.sim --llm           # use Claude for extraction/phrasing
    python -m concierge.sim --script claude --llm   # a call whose first line the rule parser cannot read
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import date

from .agent import CallAgent
from .llm import LLM
from .telemetry import Hub

MESSY_DATES = "Twelve I think, in March, and we'd head home on the fifteen"

SCRIPTS = {
    "demo": [
        "Hi, I'd like a room from March 12th to the 15th",
        "Two adults and our daughter, she's seven",
        "Do you allow dogs?",
        "Yes please",
        "It's Alex Morgan",
        "five five five, two zero one, four four seven seven",
        "Yes",
    ],
    # First line defeats the rule parser on purpose ("twelve I think ... on the fifteen"): with --llm,
    # Claude proposes check-in, check-out AND nights=3; the guard keeps the two dates the caller
    # said and drops "nights", which the caller never said. Without --llm the agent re-asks.
    "claude": [
        MESSY_DATES,
        "Two adults and our daughter, she's seven",
        "Yes please",
        "It's Alex Morgan",
        "five five five, two zero one, four four seven seven",
        "Yes",
    ],
    "exit": ["Just checking prices for the weekend", "two of us", "no thanks, bye"],
    # A German caller: Mira switches on the first sentence, quotes the same engine total in German
    # ("906,92 US-Dollar"), and the hold ends with a rendered confirmation message.
    "german": [
        "Guten Tag, ich möchte ein Zimmer vom 12. bis 15. März",
        "Zwei Erwachsene und unsere Tochter, sie ist sieben",
        "Sind Hunde erlaubt?",
        "Ja, gerne",
        "Mein Name ist Jonas Weber",
        "plus 49 151 2345 6789",
        "Ja, das stimmt",
    ],
    "turkish": [
        "Türkçe lütfen",
        "12 Mart'tan 15 Mart'a kadar, iki yetişkin ve yedi yaşında kızımız",
        "Evet, ayırın",
        "Adım Ayşe Yılmaz",
        "beş beş beş, iki sıfır bir, dört dört yedi yedi",
        "Evet, doğru",
    ],
    # Press 0 mid-call (typed as the phrase the key stands for): prints the front-desk handoff card.
    "handoff": ["Two adults from May 3rd for 2 nights", "Is there a rooftop helipad?", "0"],
}


async def run(script: list[str] | None, use_llm: bool, today: date | None) -> None:
    hub = Hub()
    agent = CallAgent("cli", hub, LLM(enabled=use_llm), caller_id="+15550100", today=today, channel="cli")
    r = agent.start()
    print(f"\n[{r.state.value}] AGENT: {r.text}")
    lines = iter(script) if script else None
    while True:
        if lines is not None:
            text = next(lines, None)
            if text is None:
                break
            print(f"        CALLER: {text}")
        else:
            try:
                text = input("        YOU: ")
            except EOFError:
                break
        if text.strip() == "0":         # the keypad key: same phrase the phone line passes to the dialog
            reply, t = await agent.handle("transfer me to the front desk please", via="dtmf")
        else:
            reply, t = await agent.handle(text)
        if reply.switched:
            print(f"        LANGUAGE: {reply.switched['from']} -> {reply.switched['to']} ({reply.switched['via']})")
        print(f"[{reply.state.value}] AGENT: {reply.text}   ({t['total_ms']} ms, parser: {t['parser']})")
        for m in t["llm"]:
            if m.get("op") == "extract":
                print(f"        GUARD: claude {m['status']} {m['ms']} ms | proposed={m.get('raw')} "
                      f"| kept={m.get('kept')} | dropped={m.get('dropped')}")
        if t.get("total_check"):
            c = t["total_check"]
            print(f"        CHECK: spoken {c['spoken']} vs engine {c['engine']} -> {'match' if c['match'] else 'MISMATCH'}")
        if reply.end:
            end = dict(reply.end)
            card = end.pop("handoff", None)
            print(f"        -> end session, handoffData={end}")
            if card:
                print("        FRONT-DESK HANDOFF CARD")
                for key in ("trigger", "language_name", "caller_intent", "open_question", "summary"):
                    print(f"          {key}: {card[key]}")
                print(f"          missing: {', '.join(card['missing']) or 'nothing'}")
            for ev in hub.events:
                if ev["event"] == "confirmation":
                    print(f"        CONFIRMATION {ev['channel'].upper()} to {ev['to']} "
                          f"({ev['status']}, not sent):\n          " + ev["body"].replace("\n", "\n          "))
            break


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--script", choices=sorted(SCRIPTS))
    p.add_argument("--llm", action="store_true")
    p.add_argument("--today", help="YYYY-MM-DD (default: real today)")
    a = p.parse_args()
    today = date.fromisoformat(a.today) if a.today else None
    asyncio.run(run(SCRIPTS.get(a.script) if a.script else None, a.llm, today))


if __name__ == "__main__":
    main()
