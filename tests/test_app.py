import json

from fastapi.testclient import TestClient

from concierge import app as app_module
from concierge.app import app, build_twiml, twilio_signature

client = TestClient(app)


def test_twiml_uses_conversation_relay_with_barge_in():
    r = client.post("/voice", data={"From": "+15550100999"}, headers={"host": "demo.example.com"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/xml")
    x = r.text
    assert '<ConversationRelay url="wss://demo.example.com/ws"' in x
    assert 'interruptible="any"' in x and 'welcomeGreeting="Thanks for calling' in x
    assert 'action="https://demo.example.com/connect-action"' in x


def test_greeting_tells_the_caller_that_zero_reaches_the_front_desk():
    """The opening line must say early that key 0 transfers to a person, before the first question."""
    from concierge.fsm import WELCOME, ConciergeFSM
    low = WELCOME.lower()
    assert "press zero" in low and "front desk" in low
    assert low.index("zero") < low.index("which dates")           # the hint comes before the question
    assert ConciergeFSM().start().text == WELCOME                       # simulator and CLI speak the same line
    r = client.post("/voice", data={"From": "+15550100999"}, headers={"host": "demo.example.com"})
    assert "press zero at any time to reach the front desk" in r.text   # Twilio speaks it via welcomeGreeting


def test_websocket_conversation_relay_protocol():
    with client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": "CAtest", "from": "+15550100999"}))
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "two adults from May 3rd", "last": False}))
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "Two adults from May 3rd for 2 nights", "last": True}))
        tokens = []
        while True:
            m = ws.receive_json()
            assert m["type"] == "text" and m["interruptible"] is True
            tokens.append(m["token"])
            if m["last"]:
                break
        spoken = "".join(tokens)
        assert "Harbour View Double" in spoken and "$" in spoken
        ws.send_text(json.dumps({"type": "interrupt", "utteranceUntilInterrupt": "For Monday",
                                 "durationUntilInterruptMs": 900}))
    events = [e for e in app_module.hub.events if e["session"] == "CAtest"]
    assert any(e["event"] == "barge_in" and e["duration_ms"] == 900 for e in events)


def test_connect_action_dials_front_desk_on_handoff(monkeypatch):
    monkeypatch.setenv("FRONT_DESK_NUMBER", "+15550109999")
    r = client.post("/connect-action", data={"CallSid": "CA1", "HandoffData": json.dumps({"reason": "caller_requested_human"})})
    assert "<Dial>+15550109999</Dial>" in r.text
    r2 = client.post("/connect-action", data={"CallSid": "CA1", "HandoffData": json.dumps({"reason": "hold_placed"})})
    assert "<Hangup/>" in r2.text


def test_twilio_signature_enforced_when_token_set(monkeypatch):
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "secret")
    monkeypatch.setenv("PUBLIC_HOST", "demo.example.com")
    params = {"From": "+15550100999", "CallSid": "CA9"}
    assert client.post("/voice", data=params).status_code == 403
    sig = twilio_signature("secret", "https://demo.example.com/voice", params)
    ok = client.post("/voice", data=params, headers={"X-Twilio-Signature": sig})
    assert ok.status_code == 200


def test_browser_simulator_endpoint_runs_same_agent():
    s = client.post("/api/sim", json={}).json()
    assert s["state"] == "DATES"
    r = client.post("/api/sim", json={"session": s["session"], "text": "Two adults from May 3rd for 2 nights"}).json()
    assert r["state"] == "QUOTE" and "$" in r["reply"]


def test_outbound_trigger_requires_demo_key(monkeypatch):
    monkeypatch.setenv("OUTBOUND_DEMO_KEY", "k")
    assert client.post("/api/outbound", json={"to": "+15550100999"}).status_code == 403
    assert client.post("/api/outbound", json={"to": "bad"}, headers={"x-demo-key": "k"}).status_code == 400


def test_build_twiml_escapes_attributes():
    assert "&" not in build_twiml("a.example.com").replace("&amp;", "").replace("&quot;", "").replace("&apos;", "")


def test_dashboard_key_protects_transcripts(monkeypatch):
    monkeypatch.setenv("DASHBOARD_KEY", "k2")
    assert client.get("/").status_code == 403
    assert client.post("/api/sim", json={}).status_code == 403
    assert client.get("/?key=k2").status_code == 200


def test_websocket_handshake_signature_enforced(monkeypatch):
    import pytest
    from starlette.websockets import WebSocketDisconnect
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "secret")
    monkeypatch.setenv("PUBLIC_HOST", "demo.example.com")
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws") as ws:
            ws.receive_text()
    sig = twilio_signature("secret", "wss://demo.example.com/ws", {})
    with client.websocket_connect("/ws", headers={"X-Twilio-Signature": sig}) as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": "CAsig", "from": "+15550100999"}))


def test_dashboard_referee_is_announced_and_never_overflows():
    from pathlib import Path
    html = (Path(__file__).resolve().parents[1] / "static" / "dashboard.html").read_text()
    # A screen reader hears the verdict once per turn, not the whole check list.
    assert 'id="ref-say" class="vh" role="status" aria-live="polite" aria-atomic="true"' in html
    # The referee card keeps its natural height inside the scrolling middle column.
    assert ".mid>.referee{flex:none}" in html
    assert ":focus-visible{outline:2px solid" in html
