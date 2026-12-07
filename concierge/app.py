"""FastAPI server: Twilio voice webhook (TwiML), ConversationRelay WebSocket,
<Connect> action handler, live telemetry dashboard (SSE) and a browser simulator."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

import httpx
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse

from . import i18n
from .agent import CallAgent, mask_end
from .fsm import WELCOME, S  # noqa: F401  (WELCOME is the English greeting; kept for importers)
from .llm import LLM
from .telemetry import hub

log = logging.getLogger("concierge.app")
STATIC = Path(__file__).resolve().parent.parent / "static"
REDTEAM_DIR = STATIC.parent / "docs" / "redteam"
HANDOFF_REASONS = {"caller_requested_human", "low_understanding", "group_booking"}

app = FastAPI(title="ConciergeFSM", version="1.0.0")
llm = LLM()
sim_agents: dict[str, CallAgent] = {}


def _first(value: str | None) -> str:
    """First entry of a comma-separated proxy header ("a, b" -> "a")."""
    return (value or "").split(",")[0].strip()


def public_host(headers) -> str:
    """The hostname Twilio dialled. PUBLIC_HOST wins; otherwise what the tunnel forwarded."""
    return os.getenv("PUBLIC_HOST") or _first(headers.get("x-forwarded-host")) or headers.get("host", "")


# ------------------------------------------------------------------ Twilio signature
def twilio_signature(auth_token: str, url: str, params: dict[str, str]) -> str:
    """HMAC-SHA1 over the full URL plus the alphabetically sorted POST parameters, base64 encoded."""
    payload = url + "".join(k + params[k] for k in sorted(params))
    digest = hmac.new(auth_token.encode(), payload.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def candidate_urls(headers, scope: dict, secure_scheme: str) -> list[str]:
    """Every spelling of "the URL Twilio requested" that this request could correspond to.

    Twilio signs the exact URL it was configured with (https://host/voice, wss://host/ws),
    including the query string. Behind a tunnel or load balancer the app sees a plain-HTTP
    request for an internal host, so the public URL has to be rebuilt:

    * scheme: Twilio only talks https/wss to a public endpoint. A proxy that terminates TLS
      reports that as X-Forwarded-Proto: https. The plain scheme is tried too when the
      proxy says the outside leg was not TLS (local testing without a tunnel).
    * host: PUBLIC_HOST if set; otherwise X-Forwarded-Host, then Host.
    * port: Twilio's own helper libraries check the URL both with and without the port,
      because some proxies add or strip ":443". Same here.
    * path and query: taken raw from the ASGI scope, never decoded or re-encoded.
    """
    plain = {"https": "http", "wss": "ws"}[secure_scheme]
    schemes = [secure_scheme]
    proto = _first(headers.get("x-forwarded-proto")).lower()
    if proto in ("http", "ws") or (not proto and scope.get("scheme") in ("http", "ws")
                                   and not os.getenv("PUBLIC_HOST")):
        schemes.append(plain)
    if os.getenv("PUBLIC_HOST"):
        hosts = [os.environ["PUBLIC_HOST"].strip()]
    else:
        hosts = [h for h in (_first(headers.get("x-forwarded-host")), headers.get("host", "")) if h]
    path = (scope.get("raw_path") or scope.get("path", "").encode()).decode("latin-1")
    query = (scope.get("query_string") or b"").decode("latin-1")
    tail = path + (f"?{query}" if query else "")
    out: list[str] = []
    for scheme in schemes:
        default_port = "443" if scheme in ("https", "wss") else "80"
        for host in hosts:
            name, sep, port = host.rpartition(":")
            has_port = bool(sep) and port.isdigit()
            variants = [host, name] if has_port else [host, f"{host}:{default_port}"]
            for h in variants:
                url = f"{scheme}://{h}{tail}"
                if url not in out:
                    out.append(url)
    return out


def signature_ok(headers, scope: dict, secure_scheme: str, params: dict[str, str]) -> bool:
    """True when validation is off, or the X-Twilio-Signature matches one candidate URL."""
    token = os.getenv("TWILIO_AUTH_TOKEN")
    if not token or os.getenv("VALIDATE_TWILIO_SIGNATURE", "on") == "off":
        return True
    given = headers.get("x-twilio-signature", "")
    urls = candidate_urls(headers, scope, secure_scheme)
    ok = any(hmac.compare_digest(twilio_signature(token, u, params), given) for u in urls)
    if not ok:
        # Never log the token or the signature; the URLs alone tell you what to fix.
        log.warning("Twilio signature mismatch. Tried: %s. Set PUBLIC_HOST to the hostname in your "
                    "Twilio webhook URL if none of these is the URL Twilio calls.", ", ".join(urls))
    return ok


async def verify_twilio(request: Request) -> dict[str, str]:
    form = {k: str(v) for k, v in (await request.form()).items()}
    if not signature_ok(request.headers, request.scope, "https", form):
        raise HTTPException(403, "bad Twilio signature")
    return form


# ------------------------------------------------------------------ TwiML
HINTS = {"en": "adults, children, nights", "de": "Erwachsene, Kinder, Nächte, Rezeption",
         "tr": "yetişkin, çocuk, gece, resepsiyon"}
HINTS_ALWAYS = "Lantern Bay, Family Loft, Harbour View, Deutsch, Türkçe, English"


def default_lang() -> str:
    """The language a call starts in: DEFAULT_LANGUAGE=en|de|tr (default en)."""
    return i18n.primary(os.getenv("DEFAULT_LANGUAGE")) or "en"


def hints_for(lang: str) -> str:
    return f"{HINTS_ALWAYS}, {HINTS[lang]}"


def build_twiml(host: str) -> str:
    """<Connect><ConversationRelay>, with one nested <Language> per other language the agent
    speaks. Declaring them here is what lets a later `language` message switch speech-to-text
    and text-to-speech by code alone (Twilio docs: twiml/connect/conversationrelay, "language"
    in conversationrelay/websocket-messages; read 2026-12-04)."""
    lang = default_lang()
    provider = os.getenv("TTS_PROVIDER")
    attrs = {
        "url": f"wss://{host}/ws",
        "welcomeGreeting": i18n.t(lang, "welcome"),
        "welcomeGreetingInterruptible": "any",
        "interruptible": "any",
        # Without this, speech and key presses that arrive while Mira is talking are dropped
        # (the default is "none"), so a barge-in would stop the audio but lose the caller's words.
        "reportInputDuringAgentSpeech": "any",
        "language": i18n.code(lang),
        "dtmfDetection": "true",
        "hints": hints_for(lang),
    }
    if os.getenv("LANGUAGE_DETECTION", "off").lower() == "multi":
        # Opt-in: let speech-to-text detect the caller's language, so a German first sentence is
        # transcribed as German and tagged `lang: "de"` on the prompt. Twilio requires Deepgram
        # speech-to-text and ElevenLabs text-to-speech for "multi"; with another TTS provider the
        # session would end with an error, so it is left off and the switch works by request only.
        if (provider or "ElevenLabs") == "ElevenLabs":
            attrs["transcriptionLanguage"] = "multi"
            attrs["transcriptionProvider"] = "Deepgram"
        else:
            log.warning("LANGUAGE_DETECTION=multi needs TTS_PROVIDER=ElevenLabs; not enabled.")
    if provider:
        attrs["ttsProvider"] = provider
    if os.getenv("TTS_VOICE"):
        attrs["voice"] = os.environ["TTS_VOICE"]
    if (provider or "ElevenLabs") == "ElevenLabs":
        # ElevenLabs is the default provider and does not normalise text unless asked:
        # "on" makes it read "$906.92" and "March 12th" as words instead of symbols.
        attrs["elevenlabsTextNormalization"] = os.getenv("TTS_TEXT_NORMALIZATION", "on")
    a = " ".join(f"{k}={quoteattr(v)}" for k, v in attrs.items())
    others = ""
    for other in i18n.LANGS:
        if other == lang:
            continue
        la = {"code": i18n.code(other)}
        if provider:
            la["ttsProvider"] = provider
        voice = os.getenv(f"TTS_VOICE_{other.upper()}")          # optional: TTS_VOICE_DE, TTS_VOICE_TR, TTS_VOICE_EN
        if voice:
            la["voice"] = voice
        others += "<Language " + " ".join(f"{k}={quoteattr(v)}" for k, v in la.items()) + " />"
    return ('<?xml version="1.0" encoding="UTF-8"?><Response>'
            f'<Connect action={quoteattr(f"https://{host}/connect-action")}>'
            f"<ConversationRelay {a}>{others}</ConversationRelay></Connect></Response>")


@app.api_route("/voice", methods=["GET", "POST"])
async def voice(request: Request) -> Response:
    if request.method == "POST":
        await verify_twilio(request)
    return Response(build_twiml(public_host(request.headers)), media_type="text/xml")


@app.post("/connect-action")
async def connect_action(request: Request) -> Response:
    form = await verify_twilio(request)
    try:
        data = json.loads(form.get("HandoffData") or "{}")
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    extra = {}
    if isinstance(data.get("handoff"), dict):
        # The handoff card came back from Twilio in HandoffData: this is where a front-desk
        # system would pick it up. Shown on the dashboard with the phone number masked.
        extra["handoff"] = mask_end(data)["handoff"]
    hub.publish(form.get("CallSid", "?"), "session_end", reason=data.get("reason"),
                session_status=form.get("SessionStatus"), session_duration=form.get("SessionDuration"), **extra)
    desk = os.getenv("FRONT_DESK_NUMBER")
    if data.get("reason") in HANDOFF_REASONS:
        if desk:
            return Response(f'<?xml version="1.0" encoding="UTF-8"?><Response><Dial>{escape(desk)}</Dial></Response>',
                            media_type="text/xml")
        return Response('<?xml version="1.0" encoding="UTF-8"?><Response><Say>The front desk line is not connected '
                        "in this demo. Please call back during office hours. Goodbye.</Say><Hangup/></Response>",
                        media_type="text/xml")
    return Response('<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>', media_type="text/xml")


# ------------------------------------------------------------------ ConversationRelay WebSocket
def sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+", text.strip())
    return [p for p in parts if p]


def speech_seconds(text: str) -> float:
    """How long TTS needs to say `text`, so "end" is not sent while Mira is still talking.

    ~2.5 words per second, plus extra time for tokens that are read slowly: money, numbers
    and single letters or digits (a hold reference "L B 4 F 2 A", a phone number read back).
    END_PADDING_S (default 1.0 s) covers TTS start-up and network delay. Clamped to 2-25 s.
    """
    words = text.split()
    slow = sum(1 for w in words if len(w.strip(".,:!?")) == 1 or any(c.isdigit() for c in w))
    seconds = len(words) / 2.5 + 0.45 * slow + float(os.getenv("END_PADDING_S", "1.0"))
    return max(2.0, min(25.0, seconds))


# Keys outside the phone-number step. In the PHONE state digits are collected as a number instead.
DTMF_PHRASES = {"1": "yes", "2": "no", "*": "can you repeat that"}
DTMF_PHONE_IDLE_S = 2.5     # no key for this long -> treat the digits typed so far as the number
DTMF_PHONE_MIN, DTMF_PHONE_MAX = 7, 15
END_AFTER_INTERRUPT_S = 0.3  # the caller cut the closing sentence short: send `end` this soon


class RelaySession:
    """One ConversationRelay WebSocket. Nothing in here blocks the receive loop: the delay
    before "end" and the DTMF idle timer run as tasks, so an `interrupt` that arrives while
    the closing sentence is playing is still handled immediately."""

    def __init__(self, ws: WebSocket):
        self.ws = ws
        self.agent: CallAgent | None = None
        self.end_task: asyncio.Task | None = None
        self.end_payload: str | None = None
        self.dtmf_buf = ""
        self.dtmf_task: asyncio.Task | None = None
        self.base_lang = self.lang = i18n.code(default_lang())     # the TwiML language; the session's now

    # ---- speaking and ending
    async def respond(self, text: str, t_recv: float, via: str = "speech", stt_lang: str | None = None) -> None:
        if self.end_task and self.end_task.done():
            return      # `end` was already sent: Twilio is closing the session, nothing more may be sent
        reply, timing = await self.agent.handle(text, stt_lang=stt_lang, via=via)
        if reply.lang != self.lang:
            # The caller changed language. One `language` message switches both speech-to-text
            # and text-to-speech; the languages are declared as <Language> in the TwiML, so the
            # code alone is enough. Hints for the new language go with it.
            self.lang = reply.lang
            await self.ws.send_json({"type": "language", "ttsLanguage": reply.lang, "transcriptionLanguage": reply.lang,
                                     "hints": hints_for(i18n.primary(reply.lang) or "en")})
        chunks = sentences(reply.text)
        first_ms = None
        for i, c in enumerate(chunks):
            token = {"type": "text", "token": c + (" " if i < len(chunks) - 1 else ""),
                     "last": i == len(chunks) - 1, "interruptible": True}
            if i == 0 and reply.lang != self.base_lang:
                # `lang` on the first token speaks this reply in that language even if the
                # `language` message above has not taken effect yet (later tokens ignore it).
                token["lang"] = reply.lang
            await self.ws.send_json(token)
            if first_ms is None:
                first_ms = round((time.perf_counter() - t_recv) * 1000, 1)
        # End-to-end server latency: final prompt received -> first text token handed to Twilio.
        hub.publish(self.agent.sid, "latency", e2e_ms=first_ms, via=via, llm=bool(timing.get("llm_used")))
        if reply.end and self.end_task is None:
            # Only the first `end` of a call is scheduled. If the caller keeps talking while the
            # closing sentence plays, a later reply must not replace the handoff data (a transfer
            # to the front desk would turn into a hang-up) or push the end further away.
            self.schedule_end(json.dumps(reply.end), speech_seconds(reply.text))

    def schedule_end(self, payload: str, delay: float) -> None:
        if self.end_task and not self.end_task.done():
            self.end_task.cancel()
        self.end_payload = payload

        async def _end() -> None:
            await asyncio.sleep(delay)
            await self.ws.send_json({"type": "end", "handoffData": payload})
        self.end_task = asyncio.create_task(_end())

    # ---- caller input
    async def on_prompt(self, msg: dict) -> None:
        if msg.get("last") is False:
            return  # partial transcript (only sent when partialPrompts is enabled)
        text = msg.get("voicePrompt")
        if not isinstance(text, str) or not text.strip():
            # An empty final transcript (noise, a cough) is not an answer: no reply, and it does
            # not count towards the three misses that send the caller to the front desk.
            hub.publish(self.agent.sid, "empty_prompt", state=self.agent.fsm.state.value)
            return
        await self.respond(text, time.perf_counter(), stt_lang=msg.get("lang") if isinstance(msg.get("lang"), str) else None)

    def on_interrupt(self, msg: dict) -> None:
        self.agent.interrupt(msg.get("utteranceUntilInterrupt", ""), msg.get("durationUntilInterruptMs"))
        if self.end_task and not self.end_task.done() and self.end_payload:
            # The caller cut the goodbye short: TTS has stopped, so there is nothing left to wait for.
            self.schedule_end(self.end_payload, END_AFTER_INTERRUPT_S)

    async def on_dtmf(self, digit: str) -> None:
        t_recv = time.perf_counter()
        agent = self.agent
        hub.publish(agent.sid, "dtmf", digit=digit, state=agent.fsm.state.value)
        if agent.fsm.state == S.PHONE and (digit.isdigit() or digit == "#") and not (digit == "0" and not self.dtmf_buf):
            if self.dtmf_task and not self.dtmf_task.done():
                self.dtmf_task.cancel()
            if digit == "#":
                await self._submit_phone(t_recv)
                return
            self.dtmf_buf += digit
            if len(self.dtmf_buf) >= DTMF_PHONE_MAX:
                await self._submit_phone(t_recv)
                return

            async def _idle() -> None:
                await asyncio.sleep(DTMF_PHONE_IDLE_S)
                await self._submit_phone(time.perf_counter())
            self.dtmf_task = asyncio.create_task(_idle())
            return
        if digit == "0":
            await self.respond("transfer me to the front desk please", t_recv, via="dtmf")
        elif digit in DTMF_PHRASES:
            await self.respond(DTMF_PHRASES[digit], t_recv, via="dtmf")
        # any other key: recorded in telemetry above, otherwise ignored

    async def _submit_phone(self, t_recv: float) -> None:
        digits, self.dtmf_buf = self.dtmf_buf, ""
        if len(digits) < DTMF_PHONE_MIN:
            if digits:
                hub.publish(self.agent.sid, "dtmf", digit="", state=self.agent.fsm.state.value,
                            note=f"only {len(digits)} digits keyed, ignored")
            return
        await self.respond(" ".join(digits), t_recv, via="dtmf")

    def close(self) -> None:
        for task in (self.end_task, self.dtmf_task):
            if task and not task.done():
                task.cancel()


@app.websocket("/ws")
async def relay(ws: WebSocket) -> None:
    # ConversationRelay sends X-Twilio-Signature on the handshake, computed over the wss:// URL
    # from the TwiML with no POST parameters.
    if not signature_ok(ws.headers, ws.scope, "wss", {}):
        await ws.close(code=1008)
        return
    await ws.accept()
    sess = RelaySession(ws)
    try:
        while True:
            try:
                msg = json.loads(await ws.receive_text())
            except ValueError:
                continue                     # not JSON: ignore the frame, keep the call
            if not isinstance(msg, dict):
                continue
            kind = msg.get("type")
            if kind == "setup":
                # customParameters come from <Parameter> elements in our own TwiML, never from the
                # caller. The local simulator (concierge/relay_sim.py) sets simulated=true so that
                # the dashboard cannot show one of its sessions as a live call.
                params = msg.get("customParameters") if isinstance(msg.get("customParameters"), dict) else {}
                channel = "relay-sim" if str(params.get("simulated", "")).lower() == "true" else "phone"
                sess.agent = CallAgent(msg.get("callSid") or msg.get("sessionId") or uuid.uuid4().hex, hub, llm,
                                       caller_id=msg.get("from"), channel=channel, lang=default_lang())
                sess.agent.start()  # welcome line already spoken by TwiML welcomeGreeting
            elif sess.agent is None:
                continue
            elif kind == "prompt":
                await sess.on_prompt(msg)
            elif kind == "interrupt":
                sess.on_interrupt(msg)
            elif kind == "dtmf":
                await sess.on_dtmf(str(msg.get("digit", "")))
            elif kind == "error":
                log.warning("ConversationRelay error on %s: %s", sess.agent.sid, msg.get("description"))
                hub.publish(sess.agent.sid, "relay_error", description=msg.get("description"))
            # "info" and any future message types are ignored on purpose
    except WebSocketDisconnect:
        pass
    finally:
        sess.close()
        if sess.agent:
            hub.publish(sess.agent.sid, "call_end", state=sess.agent.fsm.state.value)


# ------------------------------------------------------------------ dashboard + simulator
def check_dashboard_key(request: Request) -> None:
    """If DASHBOARD_KEY is set, the dashboard/simulator need ?key=... (transcripts contain caller names)."""
    key = os.getenv("DASHBOARD_KEY")
    if key and not hmac.compare_digest(request.query_params.get("key", ""), key):
        raise HTTPException(403, "dashboard key required")


@app.get("/")
async def index(request: Request) -> FileResponse:
    check_dashboard_key(request)
    return FileResponse(STATIC / "dashboard.html")


@app.get("/redteam")
async def redteam_page(request: Request) -> FileResponse:
    """The red-team scorecard (SIMULATED attacks, see concierge/redteam)."""
    check_dashboard_key(request)
    return FileResponse(STATIC / "redteam.html")


@app.get("/api/redteam")
async def redteam_data(request: Request) -> dict:
    """The latest red-team scorecard and the one recorded before the fixes (docs/redteam/*.json)."""
    check_dashboard_key(request)
    out = {}
    for key, name in (("latest", "scorecard.json"), ("before", "scorecard-before.json")):
        path = REDTEAM_DIR / name
        out[key] = json.loads(path.read_text()) if path.exists() else None
    if not out["latest"]:
        raise HTTPException(404, "no red-team run yet: make redteam")
    return out


@app.get("/healthz")
async def healthz() -> dict:
    return {"ok": True, "llm": llm.enabled, "model": llm.model, "llm_last_error": llm.last_error}


@app.get("/api/events")
async def events(request: Request) -> StreamingResponse:
    check_dashboard_key(request)
    q = hub.subscribe()

    async def gen():
        try:
            for ev in list(hub.events)[-300:]:
                yield f"data: {json.dumps(ev, default=str)}\n\n"
            while not await request.is_disconnected():
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                    yield f"data: {json.dumps(ev, default=str)}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            hub.unsubscribe(q)
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.post("/api/sim")
async def sim(request: Request) -> dict:
    """Text simulator over the exact same agent stack (no phone needed)."""
    if os.getenv("SIMULATOR", "on") == "off":
        raise HTTPException(404)
    check_dashboard_key(request)
    t_recv = time.perf_counter()
    body = await request.json()
    sid = body.get("session") or ""
    text = (body.get("text") or "").strip()[:500]
    if sid not in sim_agents:
        if len(sim_agents) > 200:
            sim_agents.clear()
        sid = "sim-" + uuid.uuid4().hex[:8]
        sim_agents[sid] = CallAgent(sid, hub, llm, caller_id=None, channel="simulator", lang=default_lang())
        r = sim_agents[sid].start()
        if not text:
            return {"session": sid, "reply": r.text, "state": r.state.value, "end": None, "lang": r.lang}
    agent = sim_agents[sid]
    if body.get("interrupt"):
        agent.interrupt(body["interrupt"])
    reply, timing = await agent.handle(text)
    hub.publish(sid, "latency", e2e_ms=round((time.perf_counter() - t_recv) * 1000, 1), via="simulator",
                llm=bool(timing.get("llm_used")))
    return {"session": sid, "reply": reply.text, "state": reply.state.value, "end": reply.end, "timing": timing,
            "lang": reply.lang}


@app.post("/api/outbound")
async def outbound(request: Request) -> dict:
    """Optional: let a judge trigger an outbound call to their own phone.
    Guarded by OUTBOUND_DEMO_KEY; uses the Twilio REST API with your credentials."""
    key = os.getenv("OUTBOUND_DEMO_KEY")
    if not key or not hmac.compare_digest(request.headers.get("x-demo-key", ""), key):
        raise HTTPException(403)
    to = (await request.json()).get("to", "")
    if not re.fullmatch(r"\+[1-9]\d{7,14}", to):
        raise HTTPException(400, "E.164 number required")
    sid, token, from_ = os.getenv("TWILIO_ACCOUNT_SID"), os.getenv("TWILIO_AUTH_TOKEN"), os.getenv("TWILIO_NUMBER")
    if not (sid and token and from_):
        raise HTTPException(500, "Twilio credentials not configured")
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.post(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json", auth=(sid, token),
                         data={"To": to, "From": from_, "Url": f"https://{public_host(request.headers)}/voice"})
    if r.status_code >= 300:
        raise HTTPException(502, "Twilio rejected the call")
    return {"ok": True, "call_sid": r.json().get("sid")}


@app.get("/favicon.ico")
async def favicon() -> HTMLResponse:
    return HTMLResponse("", status_code=204)
