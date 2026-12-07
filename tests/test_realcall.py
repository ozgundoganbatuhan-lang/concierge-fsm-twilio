"""Real-call readiness: signature validation behind a tunnel, ConversationRelay message
shapes, DTMF, the delay before `end`, and the end-to-end latency metric."""
import json
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from concierge import app as app_module
from concierge.app import app, build_twiml, candidate_urls, speech_seconds, twilio_signature

client = TestClient(app)


def drain_text(ws) -> str:
    """Read `text` tokens until the one marked last; return what Mira said."""
    out = []
    while True:
        m = ws.receive_json()
        assert m["type"] == "text", m
        # Exactly the fields Twilio documents for a text message.
        assert set(m) == {"type", "token", "last", "interruptible"}
        out.append(m["token"])
        if m["last"]:
            return "".join(out)


def events(sid, name=None):
    return [e for e in app_module.hub.events if e["session"] == sid and (name is None or e["event"] == name)]


# ------------------------------------------------------------------ signature behind a tunnel
def test_candidate_urls_rebuild_the_public_url_from_proxy_headers(monkeypatch):
    monkeypatch.delenv("PUBLIC_HOST", raising=False)
    headers = {"host": "127.0.0.1:8000", "x-forwarded-host": "abcd.ngrok-free.app", "x-forwarded-proto": "https"}
    scope = {"scheme": "ws", "raw_path": b"/ws", "query_string": b""}
    urls = candidate_urls(headers, scope, "wss")
    assert urls[0] == "wss://abcd.ngrok-free.app/ws"            # forwarded host first, secure scheme
    assert "wss://abcd.ngrok-free.app:443/ws" in urls          # with the default port
    assert "wss://127.0.0.1/ws" in urls                         # Host header without its port
    assert not any(u.startswith("ws://") for u in urls)         # proxy said https: no plain scheme
    # query string is kept raw, never re-encoded
    scope = {"scheme": "http", "raw_path": b"/voice", "query_string": b"a=1%202&b=x"}
    assert candidate_urls(headers, scope, "https")[0] == "https://abcd.ngrok-free.app/voice?a=1%202&b=x"


def test_public_host_overrides_forwarded_headers(monkeypatch):
    monkeypatch.setenv("PUBLIC_HOST", "demo.example.com")
    headers = {"host": "evil.example.net", "x-forwarded-host": "evil.example.net"}
    urls = candidate_urls(headers, {"scheme": "http", "raw_path": b"/ws", "query_string": b""}, "wss")
    assert urls == ["wss://demo.example.com/ws", "wss://demo.example.com:443/ws"]


def test_webhook_signature_valid_behind_tunnel_without_public_host(monkeypatch):
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "secret")
    monkeypatch.delenv("PUBLIC_HOST", raising=False)
    params = {"From": "+15550100999", "CallSid": "CAtun"}
    sig = twilio_signature("secret", "https://abcd.ngrok-free.app/voice", params)
    fwd = {"X-Forwarded-Host": "abcd.ngrok-free.app", "X-Forwarded-Proto": "https"}
    ok = client.post("/voice", data=params, headers={**fwd, "X-Twilio-Signature": sig})
    assert ok.status_code == 200 and 'url="wss://abcd.ngrok-free.app/ws"' in ok.text
    # A signature made for another host is still refused.
    bad = twilio_signature("secret", "https://other.example.com/voice", params)
    assert client.post("/voice", data=params, headers={**fwd, "X-Twilio-Signature": bad}).status_code == 403


def test_websocket_signature_valid_behind_tunnel(monkeypatch):
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "secret")
    monkeypatch.delenv("PUBLIC_HOST", raising=False)
    fwd = {"X-Forwarded-Host": "abcd.ngrok-free.app", "X-Forwarded-Proto": "https"}
    # Twilio signs the wss:// URL from the TwiML, with no parameters.
    sig = twilio_signature("secret", "wss://abcd.ngrok-free.app/ws", {})
    with client.websocket_connect("/ws", headers={**fwd, "X-Twilio-Signature": sig}) as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": "CAtunws", "from": "+15550100999"}))
    # Signed with the port spelled out: accepted too (proxies add or strip :443).
    sig443 = twilio_signature("secret", "wss://abcd.ngrok-free.app:443/ws", {})
    with client.websocket_connect("/ws", headers={**fwd, "X-Twilio-Signature": sig443}) as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": "CAtunws2"}))
    # An https:// signature for the same host is not a valid WebSocket signature.
    wrong = twilio_signature("secret", "https://abcd.ngrok-free.app/ws", {})
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws", headers={**fwd, "X-Twilio-Signature": wrong}) as ws:
            ws.receive_text()


# ------------------------------------------------------------------ TwiML and message shapes
def test_twiml_reports_caller_input_during_agent_speech_and_normalises_text(monkeypatch):
    monkeypatch.delenv("TTS_PROVIDER", raising=False)
    x = build_twiml("demo.example.com")
    assert 'reportInputDuringAgentSpeech="any"' in x      # default is "none": barge-in words would be lost
    assert 'dtmfDetection="true"' in x and 'interruptible="any"' in x
    assert 'elevenlabsTextNormalization="on"' in x        # default provider reads "$906.92" as words
    monkeypatch.setenv("TTS_PROVIDER", "Google")
    assert "elevenlabsTextNormalization" not in build_twiml("demo.example.com")


def test_full_setup_message_and_unknown_types_are_tolerated():
    setup = {"type": "setup", "sessionId": "VX0", "accountSid": "AC0", "parentCallSid": "", "callSid": "CAfull",
             "from": "+18005550100", "to": "+18005550101", "forwardedFrom": "", "callType": "PSTN",
             "callerName": "", "direction": "inbound", "callStatus": "RINGING", "customParameters": {}}
    with client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps(setup))
        ws.send_text(json.dumps({"type": "info", "name": "configUpdated", "value": {}}))     # ignored
        ws.send_text(json.dumps({"type": "error", "description": "code: 64107"}))             # logged
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "Two adults from May 3rd for 2 nights",
                                 "lang": "en-US", "last": True}))
        assert "Harbour View Double" in drain_text(ws)
    assert events("CAfull", "relay_error")[0]["description"] == "code: 64107"
    assert events("CAfull", "call_start")[0]["caller"].endswith("0100")


def test_end_message_shape_and_delay_so_the_goodbye_is_not_cut_off(monkeypatch):
    monkeypatch.setattr(app_module, "speech_seconds", lambda text: 0.5)
    with client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": "CAend"}))
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "no thanks, bye", "last": True}))
        assert "Goodbye" in drain_text(ws)
        t0 = time.perf_counter()
        end = ws.receive_json()
        waited = time.perf_counter() - t0
    assert set(end) == {"type", "handoffData"} and end["type"] == "end"
    assert isinstance(end["handoffData"], str) and json.loads(end["handoffData"])["reason"] == "caller_exit"
    assert waited >= 0.4            # `end` waits for the closing sentence


def test_speech_seconds_gives_slow_tokens_more_time():
    closing = ("Done. Your hold reference is L B 0 4 E C. Our front desk will call you within the hour "
               "to confirm and take payment. Thanks for calling The Lantern Bay Inn. Goodbye!")
    plain = "Thanks for calling. Have a lovely day and goodbye for now!"
    assert speech_seconds(closing) > len(closing.split()) / 2.5 + 2.5    # letters and digits read one by one
    assert 2.0 <= speech_seconds("Bye.") <= 3.0 and speech_seconds(closing) > speech_seconds(plain)
    assert speech_seconds("word " * 500) == 25.0


# ------------------------------------------------------------------ DTMF
def to_quote(ws, sid):
    ws.send_text(json.dumps({"type": "setup", "callSid": sid, "from": "+15550100999"}))
    ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "Two adults from May 3rd for 2 nights", "last": True}))
    drain_text(ws)


def test_dtmf_1_and_2_answer_yes_and_no_and_star_repeats():
    with client.websocket_connect("/ws") as ws:
        to_quote(ws, "CAdtmf1")
        ws.send_text(json.dumps({"type": "dtmf", "digit": "*"}))
        assert "Harbour View Double" in drain_text(ws)                 # * = repeat the quote
        ws.send_text(json.dumps({"type": "dtmf", "digit": "7"}))       # unmapped key: ignored, no reply
        ws.send_text(json.dumps({"type": "dtmf", "digit": "2"}))
        assert "different dates" in drain_text(ws)                     # 2 = no
        ws.send_text(json.dumps({"type": "dtmf", "digit": "1"}))
        assert "What name" in drain_text(ws)                           # 1 = yes
    assert [e["digit"] for e in events("CAdtmf1", "dtmf")] == ["*", "7", "2", "1"]


def test_dtmf_keys_in_a_phone_number_ending_with_pound():
    with client.websocket_connect("/ws") as ws:
        to_quote(ws, "CAdtmf2")
        for line in ("yes", "Sam Lee"):
            ws.send_text(json.dumps({"type": "prompt", "voicePrompt": line, "last": True}))
            drain_text(ws)
        for d in "5552014477":
            ws.send_text(json.dumps({"type": "dtmf", "digit": d}))     # includes a 0: a digit here, not "front desk"
        ws.send_text(json.dumps({"type": "dtmf", "digit": "#"}))
        summary = drain_text(ws)
    assert "5 5 5, 2 0 1, 4 4 7 7" in summary and "Shall I place the hold?" in summary


def test_dtmf_phone_number_is_submitted_after_an_idle_pause(monkeypatch):
    monkeypatch.setattr(app_module, "DTMF_PHONE_IDLE_S", 0.2)
    with client.websocket_connect("/ws") as ws:
        to_quote(ws, "CAdtmf3")
        for line in ("yes", "Sam Lee"):
            ws.send_text(json.dumps({"type": "prompt", "voicePrompt": line, "last": True}))
            drain_text(ws)
        for d in "5552014477":
            ws.send_text(json.dumps({"type": "dtmf", "digit": d}))
        assert "4 4 7 7" in drain_text(ws)                              # no pound key needed


def test_dtmf_0_hands_off_and_an_interrupt_is_handled_while_end_is_pending(monkeypatch):
    """The wait before `end` must not block the receive loop: a barge-in during the closing
    sentence is recorded at once and `end` follows promptly instead of after the full delay."""
    monkeypatch.setattr(app_module, "speech_seconds", lambda text: 30.0)
    with client.websocket_connect("/ws") as ws:
        to_quote(ws, "CAdtmf0")
        ws.send_text(json.dumps({"type": "dtmf", "digit": "0"}))
        assert "front desk" in drain_text(ws)
        t0 = time.perf_counter()
        ws.send_text(json.dumps({"type": "interrupt", "utteranceUntilInterrupt": "Of course. I'll",
                                 "durationUntilInterruptMs": 700}))
        end = ws.receive_json()
        waited = time.perf_counter() - t0
        assert events("CAdtmf0", "barge_in")[-1]["duration_ms"] == 700   # handled before `end` went out
    assert end["type"] == "end" and json.loads(end["handoffData"])["reason"] == "caller_requested_human"
    assert waited < 5.0             # not the 30 s the blocked version would have taken


# ------------------------------------------------------------------ end-to-end latency metric
def test_latency_event_measures_prompt_received_to_first_token_sent():
    with client.websocket_connect("/ws") as ws:
        to_quote(ws, "CAlat")
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "yes", "last": True}))
        drain_text(ws)
    lat = events("CAlat", "latency")
    assert len(lat) == 2 and all(e["via"] == "speech" and 0 <= e["e2e_ms"] < 500 for e in lat)
    assert all(e["llm"] is False for e in lat)
    s = client.post("/api/sim", json={}).json()
    client.post("/api/sim", json={"session": s["session"], "text": "May 3rd for 2 nights"})
    sim_lat = events(s["session"], "latency")
    assert len(sim_lat) == 1 and sim_lat[0]["via"] == "simulator"
    assert events(s["session"], "call_start")[0]["channel"] == "simulator"      # the dashboard's SIM badge


def test_dashboard_has_sim_and_live_badges_and_percentiles():
    html = client.get("/").text
    for needle in ('id="mode"', "SIM", "LIVE CALL", "p95", "rules (model error)", "total_check"):
        assert needle in html
    assert "Spoken total == engine total. The model did no math." not in html   # the old hard-coded line
