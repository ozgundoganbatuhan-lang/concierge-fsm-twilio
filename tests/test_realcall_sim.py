"""Regression tests driven by the SIMULATED ConversationRelay caller (concierge/relay_sim.py).

Each test places a simulated call against the real app running under uvicorn on a local
port: signed voice webhook, signed WebSocket handshake, `setup`, scripted `prompt` /
`interrupt` / `dtmf` messages, `end`, and the signed <Connect> action callback. No Twilio
service and no phone network are involved, and these tests do not show that a real call works.
"""
import asyncio
import json
import os

import httpx
import pytest
import websockets

from concierge import app as app_module
from concierge.relay_sim import (SCENARIOS, SIM_PUBLIC_HOST, TEST_AUTH_TOKEN, LocalServer, RelaySimulator,
                                 percentile, sign, validate_outbound)


@pytest.fixture(scope="module")
def server():
    with LocalServer() as srv:
        yield srv
    assert os.getenv("TWILIO_AUTH_TOKEN") is None       # the test token does not leak into other tests


@pytest.fixture(autouse=True)
def fast_endings(monkeypatch):
    # The app waits for the closing sentence before `end`; keep that wait short in tests.
    monkeypatch.setattr(app_module, "speech_seconds", lambda text: 0.4)
    monkeypatch.delenv("FRONT_DESK_NUMBER", raising=False)


def call(server, scenario, steps=None, **kw):
    res = asyncio.run(RelaySimulator(server.url, time_scale=0, **kw).run(scenario, steps))
    assert res.protocol_errors == [], res.protocol_errors
    return res


def events(sid, name=None):
    return [e for e in app_module.hub.events if e["session"] == sid and (name is None or e["event"] == name)]


# ------------------------------------------------------------------ signature and message shapes
def test_sign_matches_twilios_published_examples():
    params = {"CallSid": "CA1234567890ABCDE", "Caller": "+12349013030", "Digits": "1234",
              "From": "+12349013030", "To": "+18005551212"}
    url = "https://mycompany.com/myapp.php?foo=1&bar=2"
    assert sign("12345", url, params) == "0/KCTR6DLpKmkAf8muzZqo1nDgQ="
    assert sign("12345", url, {**params, "Caller": "+14158675309", "From": "+14158675309"}) == "RSOYDt4T1cUTdK1PDd93/VVr8B8="


def test_simulator_rejects_messages_twilio_would_reject():
    assert validate_outbound({"type": "text", "token": "Hi.", "last": True, "interruptible": True}) is None
    assert validate_outbound({"type": "end", "handoffData": "{}"}) is None
    assert "unexpected fields" in validate_outbound({"type": "text", "token": "Hi.", "final": True})
    assert "missing fields" in validate_outbound({"type": "text", "last": True})
    assert "handoffData must be a string" in validate_outbound({"type": "end", "handoffData": {"reason": "x"}})
    assert "unknown message type" in validate_outbound({"type": "speak", "text": "Hi."})


def test_wrong_or_missing_signature_is_refused_on_webhook_and_websocket(server):
    fwd = {"X-Forwarded-Host": SIM_PUBLIC_HOST, "X-Forwarded-Proto": "https"}
    assert httpx.post(server.url + "/voice", data={"CallSid": "CAx"}, headers=fwd).status_code == 403
    with pytest.raises(httpx.HTTPStatusError):                       # signed with another token
        asyncio.run(RelaySimulator(server.url, auth_token="some-other-token", time_scale=0).run("hangup"))

    async def handshake(signature):
        ws_url = server.url.replace("http", "ws", 1) + "/ws"
        async with websockets.connect(ws_url, additional_headers={**fwd, "X-Twilio-Signature": signature}) as ws:
            await ws.send(json.dumps({"type": "setup", "callSid": "CAsig"}))
            await ws.send(json.dumps({"type": "prompt", "voicePrompt": "bye", "last": True}))
            return json.loads(await asyncio.wait_for(ws.recv(), 3))

    good = sign(TEST_AUTH_TOKEN, f"wss://{SIM_PUBLIC_HOST}/ws")
    assert asyncio.run(handshake(good))["type"] == "text"
    for bad in (sign("some-other-token", f"wss://{SIM_PUBLIC_HOST}/ws"),
                sign(TEST_AUTH_TOKEN, f"https://{SIM_PUBLIC_HOST}/ws"), ""):
        with pytest.raises((websockets.ConnectionClosed, websockets.InvalidStatus, websockets.InvalidHandshake)):
            asyncio.run(handshake(bad))


# ------------------------------------------------------------------ whole calls
def test_booking_call_with_wrong_transcripts_blind_yes_and_split_phone_number(server):
    res = call(server, "booking")
    said = res.agent_lines
    assert 'url="wss://%s/ws"' % SIM_PUBLIC_HOST in res.twiml and res.relay_attrs["reportInputDuringAgentSpeech"] == "any"
    # "march twelve to the fifteen" (speech-to-text dropped the ordinals) is still two dates
    assert "March 12th to Monday, March 15th, that's 3 nights" in said[1]
    # "to adults and our daughter she's seven": the homophone is read as two adults
    assert "2 adults and 1 child aged 7" in said[2] and "$906.92" in said[2]
    # the caller said yes before the price was spoken: the total is repeated, nothing is booked yet
    barge = events(res.call_sid, "barge_in")[0]
    assert barge["total_heard"] is False and "$906.92" not in barge["heard"]
    assert said[3].startswith("To be clear, the total is $906.92")
    # the phone number arrived as two final transcripts and is put back together
    assert "5 5 5, 2 0 1, 4 4 7 7" in said[-2] and "Shall I place the hold?" in said[-2]
    assert res.closed_by == "app_end" and res.handoff["reason"] == "hold_placed"
    assert res.handoff["total"] == "906.92" and res.handoff["phone"] == "5552014477"
    assert res.action_status == 200 and "<Hangup/>" in res.action_twiml
    assert [m["type"] for m in res.app_messages].count("end") == 1
    # every spoken total was checked against the price engine on that turn
    checks = [e["total_check"] for e in events(res.call_sid, "turn") if e.get("total_check")]
    assert len(checks) >= 3 and all(c["match"] for c in checks)


def test_simulated_sessions_are_labelled_and_never_shown_as_live_calls(server):
    res = call(server, "price_reask")
    start = events(res.call_sid, "call_start")[0]
    assert start["channel"] == "relay-sim" and res.call_sid.startswith("CASIM")
    html = httpx.get(server.url + "/").text
    assert '"relay-sim"' in html and "SIMULATED CALL" in html
    # A setup message without the marker (what Twilio sends) is still a phone call.

    async def plain_setup():
        hdr = {"X-Forwarded-Host": SIM_PUBLIC_HOST, "X-Forwarded-Proto": "https",
               "X-Twilio-Signature": sign(TEST_AUTH_TOKEN, f"wss://{SIM_PUBLIC_HOST}/ws")}
        async with websockets.connect(server.url.replace("http", "ws", 1) + "/ws", additional_headers=hdr) as ws:
            await ws.send(json.dumps({"type": "setup", "callSid": "CAnotsim", "customParameters": {}}))
            await ws.send(json.dumps({"type": "prompt", "voicePrompt": "bye", "last": True}))
            await asyncio.wait_for(ws.recv(), 3)
    asyncio.run(plain_setup())
    assert events("CAnotsim", "call_start")[0]["channel"] == "phone"


def test_barge_in_mid_quote_then_caller_exit(server):
    res = call(server, "barge_in")
    barge = events(res.call_sid, "barge_in")[0]
    assert barge["duration_ms"] > 0 and barge["state"] == "QUOTE" and barge["total_heard"] is False
    assert res.agent_lines[2].startswith("To be clear, the total is $381.14")
    assert res.agent_lines[3].startswith("Wonderful")              # the second yes was a real yes
    assert res.handoff["reason"] == "caller_exit" and res.handoff["name"] == "Sam Lee"
    assert "<Hangup/>" in res.action_twiml


def test_dtmf_0_while_the_agent_is_speaking_transfers_to_the_front_desk(server, monkeypatch):
    res = call(server, "dtmf_handoff")
    assert "front desk" in res.agent_lines[-1]
    assert res.handoff["reason"] == "caller_requested_human" and res.handoff["total"] == "381.14"
    assert "front desk line is not connected" in res.action_twiml   # no FRONT_DESK_NUMBER configured
    assert [e["digit"] for e in events(res.call_sid, "dtmf")] == ["0"]
    assert events(res.call_sid, "latency")[-1]["via"] == "dtmf"
    monkeypatch.setenv("FRONT_DESK_NUMBER", "+15550100777")
    res = call(server, "dtmf_handoff")
    assert "<Dial>+15550100777</Dial>" in res.action_twiml
    assert events(res.call_sid, "session_end")[0]["reason"] == "caller_requested_human"


def test_talking_over_the_transfer_line_does_not_turn_the_transfer_into_a_hangup(server, monkeypatch):
    """Found by the simulator: after pressing 0, a caller who said "hello?" while "One moment,
    please" was playing got "Thanks again for calling. Goodbye!" and the handoff data was
    replaced by {"reason": "already_closed"}, so the action handler hung up instead of dialling."""
    monkeypatch.setenv("FRONT_DESK_NUMBER", "+15550100777")
    monkeypatch.setattr(app_module, "speech_seconds", lambda text: 1.5)
    monkeypatch.setattr(app_module, "END_AFTER_INTERRUPT_S", 0.8)
    res = call(server, "handoff_then_talk")
    assert res.agent_lines[-1] == "One moment, I'm connecting you with our front desk."
    assert not any("Goodbye" in line for line in res.agent_lines)
    assert res.handoff["reason"] == "caller_requested_human"
    assert [m["type"] for m in res.app_messages].count("end") == 1
    assert "<Dial>+15550100777</Dial>" in res.action_twiml


def test_talking_after_the_hold_is_placed_keeps_the_hold_reference(server, monkeypatch):
    monkeypatch.setattr(app_module, "speech_seconds", lambda text: 1.5)
    steps = SCENARIOS["partial_asr"] + [{"say": "Thank you so much", "heard": "thank you so much"}]
    res = call(server, "partial_asr+thanks", steps)
    assert res.agent_lines[-1] == "Thanks again for calling. Goodbye!"
    assert res.handoff["reason"] == "hold_placed" and res.handoff["ref"].startswith("LB")
    assert [m["type"] for m in res.app_messages].count("end") == 1


def test_sentence_cut_in_two_by_the_recogniser_and_an_empty_transcript(server):
    res = call(server, "partial_asr")
    said = res.agent_lines
    assert said[1] == "Got it, 2 adults. Which dates would you like to stay?"
    # "two adults from march" + "the twelve to the fifteen" = March 12th to 15th, no re-ask
    assert "March 12th to Monday, March 15th, 2 adults" in said[2] and "$588.84" in said[2]
    assert not any(line.startswith("Sorry") for line in said)
    # the empty transcript got no reply and is not counted as a miss
    assert len(events(res.call_sid, "empty_prompt")) == 1
    assert said[3].startswith("Wonderful")
    # phone number keyed in, ended with the pound key
    assert "5 5 5, 2 0 1, 4 4 7 7" in said[5]
    assert res.handoff["reason"] == "hold_placed" and res.handoff["name"] == "Dana Reyes"


def test_three_empty_transcripts_do_not_send_the_caller_to_the_front_desk(server):
    steps = [{"say": "(noise)", "heard": "", "reply": False}, {"say": "(noise)", "heard": "   ", "reply": False},
             {"say": "(noise)", "heard": "", "reply": False},
             {"say": "Two adults from May third for two nights", "heard": "two adults from May 3rd for 2 nights"},
             {"hangup": True}]
    res = call(server, "noise", steps)
    assert "$381.14" in res.agent_lines[-1] and res.end is None


def test_asking_the_price_again_repeats_the_total(server):
    res = call(server, "price_reask")
    assert res.agent_lines[2].startswith("To be clear, the total is $381.14 for 2 nights")
    assert res.handoff["reason"] == "caller_exit"


def test_caller_hangs_up_mid_sentence_and_the_server_keeps_working(server):
    res = call(server, "hangup")
    assert res.closed_by == "caller_hangup" and res.end is None
    assert events(res.call_sid, "call_end")[0]["state"] == "QUOTE"
    assert events(res.call_sid, "session_end")[0]["session_status"] == "completed"
    assert "<Hangup/>" in res.action_twiml
    assert call(server, "barge_in").handoff["reason"] == "caller_exit"     # next call is fine


def test_garbage_frames_do_not_drop_the_call(server):
    async def run():
        ws_url = server.url.replace("http", "ws", 1) + "/ws"
        hdr = {"X-Forwarded-Host": SIM_PUBLIC_HOST, "X-Forwarded-Proto": "https",
               "X-Twilio-Signature": sign(TEST_AUTH_TOKEN, f"wss://{SIM_PUBLIC_HOST}/ws")}
        async with websockets.connect(ws_url, additional_headers=hdr) as ws:
            await ws.send(json.dumps({"type": "setup", "callSid": "CAgarbage"}))
            await ws.send("not json")
            await ws.send("[1, 2]")
            await ws.send(json.dumps({"type": "prompt", "voicePrompt": "no thanks, bye", "last": True}))
            return json.loads(await asyncio.wait_for(ws.recv(), 3))
    assert asyncio.run(run())["type"] == "text"


# ------------------------------------------------------------------ timing and latency
def test_speech_timing_keeps_protocol_order(server):
    """With (scaled-down) speech timing the interrupt still arrives before the caller's prompt
    and the reply to a barge-in is the re-confirmation."""
    res = asyncio.run(RelaySimulator(server.url, time_scale=0.02).run("barge_in"))
    assert res.protocol_errors == []
    times = [t.t for t in res.turns]
    assert times == sorted(times)
    kinds = [(t.role, t.via) for t in res.turns]
    i = kinds.index(("twilio", "interrupt"))
    assert kinds[i + 1] == ("caller", "speech") and res.turns[i + 2].text.startswith("To be clear")
    assert res.handoff["reason"] == "caller_exit"


def test_every_reply_has_a_server_latency_event(server):
    res = call(server, "booking")
    lat = events(res.call_sid, "latency")
    replies = len(res.agent_lines) - 1                  # the welcome line is spoken by Twilio from the TwiML
    assert len(lat) == replies == len(res.client_latency_ms)
    assert all(0 <= e["e2e_ms"] < 500 and e["llm"] is False for e in lat)
    assert percentile([1, 2, 3, 4], 0.5) == 2 and percentile([1, 2, 3, 4], 0.95) == 4
    assert percentile(list(range(1, 101)), 0.95) == 95
