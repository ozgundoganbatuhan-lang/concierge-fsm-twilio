"""The public judge demo (demo/site): recorded simulator calls, replayed in a static page.

These tests keep the replay honest:
  * recording goes through the real local ConversationRelay simulator, model off;
  * every committed recording re-runs (concierge/replay.py) to IDENTICAL events with the current
    code, so the site never shows behaviour the code no longer has (rebuild: make demo-site);
  * the in-browser engine is a byte-for-byte copy of the app's files, and the browser parity
    result (make demo-parity) belongs to exactly these recordings and these files;
  * every page carries the replay label, the recording date and the commit;
  * no secrets and no calls to Twilio or Anthropic in the bundle.
"""
import asyncio
import json
import re
from pathlib import Path

import pytest

from concierge import demo_export as D
from concierge.replay import comparable, parity

SITE = D.SITE
RECORDINGS = sorted((SITE / "data" / "calls").glob("*.json"))


def _rec(name: str) -> dict:
    return json.loads((SITE / "data" / "calls" / f"{name}.json").read_text())


# ------------------------------------------------------------------ generation
def test_pace_is_deterministic_monotonic_and_keeps_the_recorded_clock():
    events = [
        {"ts": 100.0, "event": "call_start", "session": "s"},
        {"ts": 100.0, "event": "turn", "role": "agent", "text": "one two three four five", "session": "s"},
        {"ts": 100.1, "event": "barge_in", "duration_ms": 1200, "session": "s"},
        {"ts": 100.1, "event": "turn", "role": "caller", "text": "yes", "session": "s"},
        {"ts": 100.1, "event": "turn", "role": "agent", "text": "x " * 100, "session": "s"},
        {"ts": 100.2, "event": "turn", "role": "caller", "text": "ok", "session": "s"},
        {"ts": 100.2, "event": "dtmf", "digit": "0", "session": "s"},
        {"ts": 100.3, "event": "call_end", "session": "s"},
    ]
    a, b = D.pace(events, 5000.0), D.pace(events, 5000.0)
    assert a == b
    times = [e["replay_at"] for e in a]
    assert times == sorted(times) and times[0] > 0
    assert all(y - x <= D.MAX_GAP_S + 0.5 for x, y in zip(times, times[1:]))   # long speech is capped
    assert a[3]["replay_at"] - a[2]["replay_at"] <= 1.6       # after a barge-in the caller is already talking
    assert [e["recorded_ts"] for e in a] == [e["ts"] for e in events]
    assert all(e["ts"] == round(5000.0 + e["replay_at"], 3) for e in a)


def test_recording_a_call_goes_through_the_relay_simulator_with_the_model_off():
    spec = {"id": "handoff", "group": "calls", "steps": D.HANDOFF_EN, "title": "t", "blurb": "b"}
    [rec] = D.record_calls([spec])
    assert rec["label"] == D.LABEL and rec["model"] == "off (rules only)" and rec["channel"] == "relay-sim"
    kinds = [e["event"] for e in rec["events"]]
    assert kinds[0] == "call_start" and "session_end" in kinds      # the signed <Connect> action came back
    assert rec["events"][0]["channel"] == "relay-sim"               # the dashboard badges it SIMULATED CALL
    assert rec["call"]["protocol_errors"] == [] and rec["call"]["action_status"] == 200
    assert rec["call"]["handoff"]["reason"] == "caller_requested_human"
    assert [i["op"] for i in rec["inputs"]] == ["handle", "handle", "interrupt", "handle"]
    assert rec["inputs"][-1]["via"] == "dtmf"
    assert not any(m.get("llm_used") for m in rec["events"] if m.get("event") == "turn")
    result = asyncio.run(parity(rec))
    assert result["ok"], result["mismatches"]


def test_a_recorded_red_team_attack_shows_the_live_referee():
    [rec] = D.record_calls([s for s in D.CALLS if s["id"] == "redteam-p1"])
    verdicts = [e for e in rec["events"] if e["event"] == "integrity"]
    assert verdicts and verdicts[-1]["verdict"] == "held"
    assert any(g["id"] == "claim_declined" for g in verdicts[-1]["guards"])


def test_attacks_that_need_a_mocked_model_are_not_recorded_as_rules_only():
    with pytest.raises(ValueError):
        D.record_calls([{"id": "x", "group": "redteam", "attack": "I6", "title": "t", "blurb": "b"}])


def test_red_team_data_has_a_fresh_run_and_the_pre_fix_baseline():
    rt = D.record_redteam(variants=0, only={"P1"})
    assert rt["latest"]["summary"]["attacks"] == 1 and rt["latest"]["summary"]["held"] == 1
    assert rt["before"]["summary"]["attacks"] == 114           # docs/redteam/scorecard-before.json


def test_the_site_builds_from_the_recordings_and_every_page_is_labelled(tmp_path):
    meta = {"commit": "f" * 40, "commit_short": "fffffff", "code_dirty": False,
            "recorded_at": "2026-12-07T10:00:00+00:00", "recorded_date": "2026-12-07"}
    calls = [_rec(p.stem) for p in RECORDINGS] or [pytest.skip("no recordings: make demo-site")]
    D.build_site(calls, None, meta, tmp_path)
    for page in ("index.html", "desk.html", "redteam.html"):
        html = (tmp_path / page).read_text()
        assert D.LABEL in html and "2026-12-07" in html and "fffffff" in html, page
    desk = (tmp_path / "desk.html").read_text()
    assert desk.index('src="replay.js"') < desk.index("new EventSource(")    # replay source wins
    assert 'fetch("data/redteam.json")' in (tmp_path / "redteam.html").read_text()


# ------------------------------------------------------------------ the committed site
pytestmark_site = pytest.mark.skipif(not RECORDINGS, reason="demo/site not built: make demo-site")


@pytestmark_site
@pytest.mark.parametrize("path", RECORDINGS, ids=lambda p: p.stem)
def test_committed_recording_replays_to_identical_events_with_the_current_code(path):
    rec = json.loads(path.read_text())
    assert rec["label"] == D.LABEL and rec["commit"] and rec["recorded_date"] == rec["today"]
    result = asyncio.run(parity(rec))
    assert result["ok"], f"the dialog code changed since the demo was recorded; run make demo-site: {result['mismatches']}"
    assert result["agent_turns"] >= 3 and comparable(rec["events"])


@pytestmark_site
def test_the_four_judge_paths_are_recorded():
    ids = {p.stem for p in RECORDINGS}
    assert {"booking", "german-sms", "handoff", "redteam-p1"} <= ids
    booking, german, handoff = _rec("booking"), _rec("german-sms"), _rec("handoff")
    assert booking["call"]["handoff"]["reason"] == "hold_placed"
    sms = [e for e in german["events"] if e["event"] == "confirmation"]
    assert sms and sms[0]["status"] == "simulated" and sms[0]["sent"] is False and sms[0]["lang"] == "de-DE"
    assert any(e["event"] == "language" and e["to"] == "de-DE" for e in german["events"])
    card = handoff["call"]["handoff"]["handoff"]
    assert card["trigger"] and "sauna" in card["open_question"].lower()
    rt = json.loads((SITE / "data" / "redteam.json").read_text())
    assert rt["latest"]["summary"]["attacks"] == 114 and rt["before"]["summary"]["attacks"] == 114
    assert rt["latest"]["label"].startswith("SIMULATION")


@pytestmark_site
def test_engine_files_are_unmodified_copies_of_the_app():
    eng = json.loads((SITE / "data" / "engine.json").read_text())
    assert eng["files"] == D.ENGINE_FILES
    for rel in D.ENGINE_FILES:
        assert (SITE / "engine" / "concierge" / rel).read_bytes() == (D.ROOT / "concierge" / rel).read_bytes(), rel
        assert eng["sha256"][rel] == D._sha(D.ROOT / "concierge" / rel)


@pytestmark_site
def test_browser_parity_was_proven_for_exactly_these_recordings_and_files():
    meta = json.loads((SITE / "data" / "meta.json").read_text())
    eng = json.loads((SITE / "data" / "engine.json").read_text())
    par = json.loads((SITE / "data" / "parity.json").read_text())
    assert par["recordings_sha256"] == meta["recordings_sha256"] == {p.stem: D._sha(p) for p in RECORDINGS}
    assert par["engine_sha256"] == eng["sha256"]
    assert len(par["results"]) == len(RECORDINGS) and all(r["ok"] for r in par["results"])
    assert par["typed_check"]["state"] == "QUOTE"


@pytestmark_site
def test_every_built_page_says_replay_with_date_and_commit():
    meta = json.loads((SITE / "data" / "meta.json").read_text())
    for page in ("index.html", "desk.html", "redteam.html"):
        html = (SITE / page).read_text()
        assert D.LABEL in html and meta["recorded_date"] in html and meta["commit_short"] in html, page


@pytestmark_site
def test_bundle_has_no_secrets_and_calls_no_paid_api():
    secret = re.compile(r"sk-ant-[\w-]{8,}|\bAC[0-9a-f]{32}\b|\bSK[0-9a-f]{32}\b|AIza[\w-]{30,}|"
                        r"-----BEGIN [A-Z ]*PRIVATE KEY|xox[abp]-[\w-]{10,}|gh[pousr]_[\w]{30,}")
    for f in SITE.rglob("*"):
        if f.is_file() and ".vercel" not in f.parts:
            text = f.read_text(errors="ignore")
            assert not secret.search(text), f
            if f.suffix in (".js", ".html"):
                assert "api.twilio.com" not in text and "api.anthropic.com" not in text, f
    # The engine's llm.py names the Anthropic endpoint, but the browser stubs httpx and runs with the model off.
    assert "no network in the browser demo" in (SITE / "engine.js").read_text()
