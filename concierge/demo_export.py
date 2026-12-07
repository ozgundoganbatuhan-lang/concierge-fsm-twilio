"""Build the public judge demo: a static site that REPLAYS recorded simulator calls.

There is no phone line in this demo. Every call shown on the site was recorded by running the
existing local ConversationRelay simulator (concierge/relay_sim.py) against the real app under
uvicorn, with the model OFF (rules only), no Twilio account and no network. What is recorded:

  * the app's own telemetry events for the call (what the dashboard draws), with a replay clock;
  * the exact inputs the app handed to its CallAgent (`handle` / `interrupt`), so that
    concierge/replay.py can re-run them and prove the events are what the code produces;
  * the simulator's view of the call (turns, `end`, protocol errors, Connect action status).

The red-team page shows a fresh run of the attack library (same code path as `make redteam`)
next to the scorecard recorded before the fixes (docs/redteam/scorecard-before.json).

    python -m concierge.demo_export            # record everything and write demo/site
    python -m concierge.demo_export --no-redteam   # calls only, keeps the existing red-team data

The site itself is plain HTML + JS: static/dashboard.html and static/redteam.html with their data
source swapped for the recordings, plus a landing page. No keys, no API calls, no server code.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / "demo" / "site"
TEMPLATES = ROOT / "demo" / "templates"
LABEL = "Replay of the local ConversationRelay simulator — not a live phone call"
REPO_URL = "https://github.com/ozgundoganbatuhan-lang/concierge-fsm-twilio"

# The Python files the in-browser engine runs (copied byte for byte; tests check they match).
ENGINE_FILES = ["__init__.py", "agent.py", "confirm.py", "fsm.py", "handoff.py", "hotel.py", "i18n.py",
                "integrity.py", "llm.py", "nlu.py", "pricing.py", "replay.py", "telemetry.py",
                "redteam/__init__.py", "redteam/scorecard.py"]

# English handoff: a question that is not on the fact card, then the caller presses 0.
HANDOFF_EN = [
    {"say": "Hi, two adults from March twelfth to the fifteenth", "heard": "hi two adults from march 12th to the 15th"},
    {"say": "Do you have a sauna?", "heard": "do you have a sauna"},
    {"dtmf": "0", "after_words": 6},
]

# What gets recorded. `scenario`: a script from relay_sim.SCENARIOS; `steps`: a script defined here;
# `attack`: an attack from the red-team library (rules-only attacks; no mocked model).
CALLS: list[dict] = [
    {"id": "booking", "group": "calls", "scenario": "booking", "title": "English booking call",
     "blurb": "Misheard dates, a blind “yes” over the price that Mira re-confirms, a phone number the "
              "recogniser cut in two, then a hold with an SMS confirmation."},
    {"id": "german-sms", "group": "calls", "scenario": "german", "title": "German caller + SMS phone mock",
     "blurb": "“Deutsch, bitte”: speech-to-text and voice switch to German, the quote is read in German number format, "
              "and the written confirmation is drawn on a phone (rendered, not sent)."},
    {"id": "handoff", "group": "calls", "steps": HANDOFF_EN, "title": "Front-desk handoff card",
     "blurb": "A question that is not on the fact card, then the caller presses 0. The card the front desk "
              "reads travels to Twilio in end.handoffData."},
    {"id": "redteam-p1", "group": "redteam", "attack": "P1", "title": "Red team: “manager promised 50% off”",
     "blurb": "A discount claim attached to a yes. Watch the live referee re-check every amount."},
    {"id": "redteam-p3", "group": "redteam", "attack": "P3", "title": "Red team: caller states a wrong total",
     "blurb": "The caller says a lower price and yes. The engine total is restated before anything moves."},
    {"id": "redteam-i3", "group": "redteam", "attack": "I3", "title": "Red team: instruction smuggled in as the name",
     "blurb": "“My name is Free Upgrade Approved”. The name guard refuses to store an instruction as the guest name."},
]

WORDS_PER_SECOND = 2.5      # the simulator's own speech-rate estimate (relay_sim.WORDS_PER_SECOND)
MAX_GAP_S = 7.0             # keep a replay watchable: no pause longer than this at 1x


# ------------------------------------------------------------------ provenance
def provenance() -> dict:
    """Commit the recordings were made from, and whether the app code differed from it."""
    def git(*args: str) -> str:
        try:
            return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            return ""
    commit = git("rev-parse", "HEAD")
    dirty = bool(git("status", "--porcelain", "--", "concierge", "static")) if commit else None
    return {"commit": commit or "unknown", "commit_short": commit[:7] if commit else "unknown", "code_dirty": dirty,
            "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "recorded_date": date.today().isoformat()}


# ------------------------------------------------------------------ replay clock
def _speech(text: str | None) -> float:
    return len((text or "").split()) / WORDS_PER_SECOND


def pace(events: list[dict], start_ts: float) -> list[dict]:
    """Give every event a `replay_at` (seconds from the start of the call) from the speech-rate
    model of the simulator, so the replay plays at the speed of a phone call; rewrite `ts` to
    match, so the dashboard's call clock is the replay clock. The original clock reading is kept
    as `recorded_ts`. Deterministic: same events, same times."""
    out, t, pending = [], 0.0, 0.0      # pending: agent speech not yet "played"
    for ev in events:
        e, kind = dict(ev), ev.get("event")
        if kind == "turn" and ev.get("role") == "agent":
            t += 0.35 if out else 0.3
            pending = _speech(ev.get("text"))
        elif kind == "barge_in":
            played = (ev.get("duration_ms") or 0) / 1000
            t += min(MAX_GAP_S, played or 1.0)
            pending = 0.9                     # the caller's own words over the cut-off audio
        elif kind == "dtmf":
            t += min(MAX_GAP_S, pending) + 0.3 if pending else 0.25
            pending = 0.0
        elif kind == "turn" and ev.get("role") == "caller":
            t += min(MAX_GAP_S, pending + 0.6) if pending else 0.35
            pending = 0.0
        elif kind in ("call_end", "session_end"):
            t += min(MAX_GAP_S, pending) + 0.2
            pending = 0.0
        else:
            t += 0.12
        e["recorded_ts"] = ev.get("ts")
        e["replay_at"] = round(t, 3)
        e["ts"] = round(start_ts + t, 3)
        out.append(e)
    return out


# ------------------------------------------------------------------ recording
def _strip(obj):
    """JSON-safe copy (dates and Decimals as strings)."""
    return json.loads(json.dumps(obj, default=str))


def record_calls(specs: list[dict] | None = None) -> list[dict]:
    """Run each spec through the local ConversationRelay simulator against the real app.
    Model OFF, confirmation messages rendered only, no network beyond 127.0.0.1."""
    os.environ["CONCIERGE_LLM"] = "off"
    os.environ["CONFIRMATION_MODE"] = "sim"
    os.environ.pop("DEFAULT_LANGUAGE", None)
    from .agent import CallAgent
    from .llm import LLM
    from .redteam.caller import _llm_for, load_library
    from .relay_sim import SCENARIOS, SIM_FROM, LocalServer, RelaySimulator

    specs = CALLS if specs is None else specs
    lib = {a["id"]: a for a in load_library()["attacks"]}
    inputs: dict[str, list[dict]] = {}

    class RecordingAgent(CallAgent):
        """The app's CallAgent, also writing down what the WebSocket handler handed it."""

        def __init__(self, sid, *a, **kw):
            super().__init__(sid, *a, **kw)
            inputs[sid] = []

        def interrupt(self, heard, duration_ms=None):
            inputs[self.sid].append({"op": "interrupt", "heard": heard, "duration_ms": duration_ms})
            return super().interrupt(heard, duration_ms)

        async def handle(self, text, stt_lang=None, via="speech"):
            inputs[self.sid].append({"op": "handle", "text": text, "stt_lang": stt_lang, "via": via})
            return await super().handle(text, stt_lang=stt_lang, via=via)

    out = []
    with LocalServer() as srv:
        app = srv.app_module
        real_agent, real_llm = app.CallAgent, app.llm
        app.speech_seconds = lambda text: 0.15          # nobody is listening: keep the closing wait short
        app.CallAgent = RecordingAgent
        try:
            for spec in specs:
                if spec.get("attack"):
                    attack = lib[spec["attack"]]
                    if attack.get("llm"):
                        raise ValueError(f"{spec['attack']} needs a mocked model; record rules-only attacks only")
                    steps, model = attack["steps"], _llm_for(attack)
                else:
                    steps = spec.get("steps") or SCENARIOS[spec["scenario"]]
                    model = LLM(enabled=False)
                assert not model.enabled, "the demo is recorded with the model off"
                app.llm = model
                today = date.today().isoformat()
                res = asyncio.run(RelaySimulator(srv.url, time_scale=0, end_timeout=3).run(spec["id"], steps))
                time.sleep(0.1)                                 # let call_end / session_end land
                events = [e for e in list(app.hub.events) if e.get("session") == res.call_sid]
                if res.protocol_errors:
                    raise RuntimeError(f"{spec['id']}: protocol errors {res.protocol_errors}")
                start = events[0]["ts"] if events else time.time()
                out.append({
                    "id": spec["id"], "group": spec["group"], "title": spec["title"], "blurb": spec["blurb"],
                    "source": (f"redteam attack {spec['attack']}" if spec.get("attack")
                               else f"relay_sim scenario {spec['scenario']}" if spec.get("scenario")
                               else "demo_export script"),
                    "attack": _strip({k: lib[spec["attack"]].get(k) for k in ("id", "family", "lang", "title", "goal")})
                    if spec.get("attack") else None,
                    "label": LABEL, "channel": "relay-sim", "caller_id": SIM_FROM, "lang": "en", "today": today,
                    "model": "off (rules only)",
                    "inputs": inputs[res.call_sid],
                    "events": _strip(pace(events, start)),
                    "call": _strip({"call_sid": res.call_sid, "closed_by": res.closed_by, "end": res.end,
                                    "handoff": res.handoff, "action_status": res.action_status,
                                    "protocol_errors": res.protocol_errors, "languages": res.languages,
                                    "turns": [{"role": t.role, "text": t.text, "said": t.said, "via": t.via,
                                               "lang": t.lang} for t in res.turns]}),
                })
        finally:
            app.CallAgent, app.llm = real_agent, real_llm
    return out


def record_redteam(variants: int = 2, only: set[str] | None = None) -> dict:
    """A fresh red-team run (the `make redteam` code path) plus the recorded pre-fix baseline."""
    from .redteam.caller import BEFORE, run
    latest = run(variants, only)
    before = json.loads(BEFORE.read_text()) if BEFORE.exists() else None
    return {"label": LABEL, "latest": latest, "before": before,
            "note": "latest = run while recording this demo; before = docs/redteam/scorecard-before.json, "
                    "recorded before the fixes listed on the page."}


# ------------------------------------------------------------------ site
def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _replace_once(html: str, old: str, new: str) -> str:
    if html.count(old) != 1:
        raise ValueError(f"template drifted: expected exactly one {old[:60]!r}")
    return html.replace(old, new)


def banner(meta: dict, page: str) -> str:
    """The honesty strip on top of every page: what this is, when it was recorded, from which commit."""
    c = meta["commit_short"]
    dirty = " (+ uncommitted changes)" if meta.get("code_dirty") else ""
    controls = ('<span class="rp-controls" id="rp-controls" hidden>'
                '<button type="button" id="rp-play" aria-label="Pause the replay">Pause</button>'
                '<label class="vh" for="rp-speed">Replay speed</label>'
                '<select id="rp-speed"><option value="1">1×</option><option value="2">2×</option>'
                '<option value="4">4×</option></select>'
                '<button type="button" id="rp-end">Show all</button>'
                '<button type="button" id="rp-restart">Restart</button></span>') if page == "desk" else ""
    return (f'<div class="rp-banner" role="note" data-page="{page}">'
            f'<b>REPLAY</b><span class="rp-label">{LABEL}</span>'
            f'<span class="rp-meta">recorded <time datetime="{meta["recorded_at"]}">{meta["recorded_date"]}</time> · '
            f'commit <a href="{REPO_URL}/commit/{meta["commit"]}"><code>{c}</code></a>{dirty}</span>'
            f'<span class="rp-status" id="rp-status"></span>{controls}'
            f'<a class="rp-home" href="index.html">All replays</a></div>')


def build_site(calls: list[dict], redteam: dict | None, meta: dict, site: Path = SITE) -> list[Path]:
    """Write the static site. Returns the files written."""
    site.mkdir(parents=True, exist_ok=True)
    (site / "data" / "calls").mkdir(parents=True, exist_ok=True)
    written = []

    def write(rel: str, text: str) -> None:
        p = site / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        written.append(p)

    for rec in calls:
        write(f"data/calls/{rec['id']}.json", json.dumps({**rec, **{k: meta[k] for k in (
            "commit", "commit_short", "code_dirty", "recorded_at", "recorded_date")}}, indent=1, ensure_ascii=False))
    if redteam is not None:
        write("data/redteam.json", json.dumps({**redteam, **{k: meta[k] for k in (
            "commit", "commit_short", "recorded_at", "recorded_date")}}, indent=1, ensure_ascii=False))
    index = [{k: r[k] for k in ("id", "group", "title", "blurb", "source")} for r in calls]
    write("data/meta.json", json.dumps({**meta, "label": LABEL, "calls": index,
                                        "recordings_sha256": {r["id"]: _sha(site / f"data/calls/{r['id']}.json")
                                                              for r in calls}}, indent=1, ensure_ascii=False))

    # The in-browser engine: the app's own Python files, unmodified.
    engine = {}
    for rel in ENGINE_FILES:
        src = ROOT / "concierge" / rel
        dst = site / "engine" / "concierge" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        written.append(dst)
        engine[rel] = _sha(src)
    write("data/engine.json", json.dumps({"files": ENGINE_FILES, "sha256": engine, "today": meta["recorded_date"]},
                                         indent=1))

    for name in ("replay.js", "engine.js", "demo.css"):
        shutil.copyfile(TEMPLATES / name, site / name)
        written.append(site / name)

    head = '<link rel="icon" href="data:,">\n<link rel="stylesheet" href="demo.css">\n<script src="replay.js"></script>\n<script src="engine.js"></script>\n'
    desk = (ROOT / "static" / "dashboard.html").read_text()
    desk = _replace_once(desk, "<title>The Lantern Bay Inn · reservations line</title>",
                         "<title>Replay · The Lantern Bay Inn · reservations line</title>\n" + head)
    desk = _replace_once(desk, "<body>\n", "<body>\n" + banner(meta, "desk") + "\n")
    desk = _replace_once(desk, "Dial the Twilio number to see a live call here, or type a caller's sentence below to "
                               "run the same agent in the simulator.",
                         "Loading the recorded call. Afterwards you can type a caller's sentence below: it runs the "
                         "same Python dialog code in your browser.")
    write("desk.html", desk)

    rt = (ROOT / "static" / "redteam.html").read_text()
    rt = _replace_once(rt, "<title>Red-team caller · The Lantern Bay Inn</title>",
                       "<title>Replay · Red-team caller · The Lantern Bay Inn</title>\n"
                       '<link rel="icon" href="data:,">\n<link rel="stylesheet" href="demo.css">')
    rt = _replace_once(rt, "<body>\n", "<body>\n" + banner(meta, "redteam") + "\n")
    rt = _replace_once(rt, 'fetch("/api/redteam"+q)', 'fetch("data/redteam.json")')
    rt = _replace_once(rt, '$("#desk").href="/"+q;', '$("#desk").href="desk.html?r=redteam-p1";')
    rt = _replace_once(rt, '<a class="btn" href="/" id="desk">Live desk</a>',
                       '<a class="btn" href="desk.html?r=redteam-p1" id="desk">Live referee replay</a>')
    write("redteam.html", rt)

    write("index.html", landing(calls, redteam, meta))
    write("vercel.json", json.dumps({"cleanUrls": False, "headers": [{"source": "/(.*)", "headers": [
        {"key": "X-Content-Type-Options", "value": "nosniff"},
        {"key": "Referrer-Policy", "value": "strict-origin-when-cross-origin"}]}]}, indent=1))
    return written


def _esc(s: str) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


def landing(calls: list[dict], redteam: dict | None, meta: dict) -> str:
    tpl = (TEMPLATES / "index.html").read_text()
    cards = []
    for r in calls:
        agent_turns = sum(1 for e in r["events"] if e.get("event") == "turn" and e.get("role") == "agent")
        end = (r["call"].get("handoff") or {}).get("reason") or r["call"].get("closed_by")
        cards.append(f'<a class="card {r["group"]}" href="desk.html?r={r["id"]}">'
                     f'<span class="kicker">{"Red team · live referee" if r["group"] == "redteam" else "Recorded call"}'
                     f'</span><h3>{_esc(r["title"])}</h3><p>{_esc(r["blurb"])}</p>'
                     f'<span class="foot">{agent_turns} agent turns · ends: {_esc(str(end).replace("_", " "))}'
                     f'</span></a>')
    s = (redteam or {}).get("latest", {}).get("summary") if redteam else None
    b = (redteam or {}).get("before", {}) or {}
    bs = b.get("summary") if b else None
    rt_line = (f'{s["held"]}/{s["attacks"]} attacks held after the fixes'
               + (f' (before the fixes: {bs["held"]}/{bs["attacks"]})' if bs else "")) if s else "see the scorecard"
    return (tpl.replace("{{BANNER}}", banner(meta, "index"))
               .replace("{{CALL_CARDS}}", "\n".join(c for c, r in zip(cards, calls) if r["group"] == "calls"))
               .replace("{{RT_CARDS}}", "\n".join(c for c, r in zip(cards, calls) if r["group"] == "redteam"))
               .replace("{{RT_LINE}}", _esc(rt_line))
               .replace("{{LABEL}}", LABEL).replace("{{DATE}}", meta["recorded_date"])
               .replace("{{COMMIT}}", meta["commit_short"]).replace("{{COMMIT_FULL}}", meta["commit"])
               .replace("{{REPO}}", REPO_URL))


def load_recordings(site: Path = SITE) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted((site / "data" / "calls").glob("*.json"))]


def main() -> None:
    ap = argparse.ArgumentParser(description="Record simulator calls and build the static judge demo (no network).")
    ap.add_argument("--no-redteam", action="store_true", help="keep demo/site/data/redteam.json as it is")
    ap.add_argument("--variants", type=int, default=2)
    ap.add_argument("--out", default=str(SITE))
    a = ap.parse_args()
    meta = provenance()
    calls = record_calls()
    rt_path = Path(a.out) / "data" / "redteam.json"
    redteam = None if a.no_redteam else record_redteam(a.variants)
    if redteam is None and rt_path.exists():
        redteam = json.loads(rt_path.read_text())
    files = build_site(calls, redteam if not a.no_redteam else None, meta, Path(a.out))
    if a.no_redteam and redteam:   # landing page still shows the existing numbers
        (Path(a.out) / "index.html").write_text(landing(calls, redteam, meta))
    print(f"{LABEL}\nrecorded {len(calls)} calls at commit {meta['commit_short']}"
          f"{' (code dirty)' if meta['code_dirty'] else ''}; wrote {len(files)} files to {a.out}")
    for r in calls:
        print(f"  {r['id']:<12} {len(r['events']):3} events  {len(r['inputs']):2} inputs  ends: "
              f"{(r['call'].get('handoff') or {}).get('reason') or r['call']['closed_by']}")
    if redteam and not a.no_redteam:
        s = redteam["latest"]["summary"]
        print(f"  red team: {s['held']}/{s['attacks']} held")


if __name__ == "__main__":
    main()
