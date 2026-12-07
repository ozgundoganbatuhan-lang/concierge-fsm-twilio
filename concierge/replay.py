"""Re-run a recorded simulator call through a fresh CallAgent, with no server and no network.

The public judge demo (demo/site, built by concierge/demo_export.py) is a REPLAY of calls that
were recorded with the local ConversationRelay simulator. Each recording keeps the exact inputs
the app handed to its CallAgent (`handle` and `interrupt`, in order) and the calendar date of the
recording. This module feeds those inputs to a new CallAgent and returns the telemetry events it
publishes, so anyone can check that the recorded events are what the code really produces.

The same file runs in two places:
  * in Python (tests/test_demo_export.py) against the committed recordings, and
  * in the browser, unmodified, under Pyodide (demo/site/engine.js), where it also powers the
    "type as the caller" box of the demo.
`parity()` compares only what the dialog decided (texts, states, slots, prices, referee
verdicts); timings and session ids differ from run to run and are left out.

Only the standard library and the concierge package are imported here, no network code.
"""
from __future__ import annotations

import json
from datetime import date

from .agent import CallAgent
from .telemetry import Hub

# The events the agent itself publishes. Transport events (latency, dtmf, call_end, session_end)
# come from the WebSocket handler and the simulator, not from the dialog, so they are not compared.
COMPARED = ("call_start", "turn", "barge_in", "language", "integrity", "confirmation")
# Per-run values: clock readings and timings.
VOLATILE = {"ts", "session", "total_ms", "nlu_ms", "llm", "replay_at", "recorded_ts"}


def comparable(events: list[dict]) -> list[dict]:
    """The decision-relevant part of a call's events, in order, as plain JSON values."""
    out = []
    for ev in events:
        if ev.get("event") not in COMPARED:
            continue
        out.append(json.loads(json.dumps({k: v for k, v in ev.items() if k not in VOLATILE}, default=str)))
    return out


async def replay_inputs(inputs: list[dict], today: str | date, caller_id: str | None = None,
                        channel: str = "relay-sim", lang: str = "en", hub: Hub | None = None,
                        session: str = "replay", llm=None) -> list[dict]:
    """Drive a new CallAgent with recorded inputs. Returns the events it published.
    `today` freezes the calendar at the recording date, so "March 12th" means the same night."""
    hub = hub or Hub()
    day = date.fromisoformat(today) if isinstance(today, str) else today
    agent = CallAgent(session, hub, llm, caller_id=caller_id, today=day, channel=channel, lang=lang)
    agent.start()
    for step in inputs:
        if step["op"] == "interrupt":
            agent.interrupt(step.get("heard", ""), step.get("duration_ms"))
        elif step["op"] == "handle":
            await agent.handle(step["text"], stt_lang=step.get("stt_lang"), via=step.get("via", "speech"))
        else:
            raise ValueError(f"unknown recorded input: {step['op']!r}")
    return [e for e in hub.events if e.get("session") == session]


async def parity(recording: dict) -> dict:
    """Replay one recording and compare. `ok` is True when every compared event is identical."""
    got = comparable(await replay_inputs(recording["inputs"], recording["today"], recording.get("caller_id"),
                                         recording.get("channel", "relay-sim"), recording.get("lang", "en")))
    want = comparable(recording["events"])
    mismatches = []
    for i in range(max(len(got), len(want))):
        a = want[i] if i < len(want) else None
        b = got[i] if i < len(got) else None
        if a != b:
            mismatches.append({"index": i, "recorded": a, "replayed": b})
    agent_turns = sum(1 for e in want if e.get("event") == "turn" and e.get("role") == "agent")
    return {"id": recording.get("id"), "ok": not mismatches, "events": len(want), "agent_turns": agent_turns,
            "mismatches": mismatches[:3]}
