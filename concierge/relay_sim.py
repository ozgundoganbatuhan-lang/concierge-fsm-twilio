"""SIMULATED Twilio ConversationRelay caller. Not a real call, not Twilio.

This script plays Twilio's side of a ConversationRelay session against a locally running
copy of the app, over real HTTP and a real WebSocket:

  1. POST /voice with a signed form, like Twilio's voice webhook, and read the TwiML.
  2. Open the WebSocket URL from the TwiML with an X-Twilio-Signature header computed from a
     TEST auth token (HMAC-SHA1 over the wss:// URL, no parameters), through the same
     X-Forwarded-* headers a tunnel adds.
  3. Send `setup`, then scripted `prompt`, `interrupt` and `dtmf` messages with speech timing.
  4. Check every message the app sends against the documented message shapes and answer a
     bad one with an `error` message, as Twilio does (error 64107).
  5. On `end`: close the socket and POST the signed <Connect> action callback.

Message shapes follow https://www.twilio.com/docs/voice/conversationrelay/websocket-messages
(read 2026-12-04). What this cannot reproduce: Twilio's speech-to-text, text-to-speech, the
phone network and their delays. Transcripts are scripted, including the wrong ones.

    python -m concierge.relay_sim --list
    python -m concierge.relay_sim --scenario barge_in --url http://127.0.0.1:8000
    python -m concierge.relay_sim --bench 20            # starts its own local server
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import math
import os
import socket
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

import httpx
import websockets

# A made-up token used only to sign simulated requests. It is not a Twilio credential.
TEST_AUTH_TOKEN = "simulated-test-auth-token-not-a-secret"
SIM_PUBLIC_HOST = "simulated-tunnel.example.test"
SIM_FROM, SIM_TO = "+15550100999", "+15550100100"

WORDS_PER_SECOND = 2.5          # speech rate used when no real audio clip sets the timing
TTS_START_S = 0.25              # time from first text token to first audible TTS
ASR_FINAL_S = 0.45              # end of caller speech -> final transcript (`prompt`) arrives
BARGE_DETECT_S = 0.30           # caller starts talking -> Twilio stops TTS and sends `interrupt`

# App -> Twilio messages: allowed keys and required keys, from the Twilio docs.
OUTBOUND_SHAPES = {
    "text": ({"type", "token", "last", "lang", "interruptible", "preemptible"}, {"token"}),
    "play": ({"type", "source", "loop", "preemptible", "interruptible"}, {"source"}),
    "sendDigits": ({"type", "digits"}, {"digits"}),
    "language": ({"type", "ttsLanguage", "transcriptionLanguage", "hints", "ttsProvider", "voice",
                  "transcriptionProvider", "speechModel"}, set()),
    "end": ({"type", "handoffData"}, set()),
    "config": ({"type", "language", "session"}, set()),
    "hints": ({"type", "hints"}, {"hints"}),
}


def sign(auth_token: str, url: str, params: dict[str, str] | None = None) -> str:
    """Twilio request signature, written here independently of the app's own validator:
    base64(HMAC-SHA1(token, url + each POST key and value, keys sorted))."""
    data = url
    for key in sorted(params or {}):
        data += key + (params or {})[key]
    return base64.b64encode(hmac.new(auth_token.encode(), data.encode(), hashlib.sha1).digest()).decode()


def validate_outbound(msg: object, declared: set[str] | None = None) -> str | None:
    """None if Twilio would accept this app message, else a description of what is wrong.
    `declared`: the language codes the session has settings for (the <ConversationRelay>
    language plus its <Language> elements). A `language` message for any other code must
    give the provider and voice / speech model in full, and a `text` token may only name a
    declared language."""
    if not isinstance(msg, dict) or msg.get("type") not in OUTBOUND_SHAPES:
        return f"unknown message type: {msg.get('type') if isinstance(msg, dict) else type(msg).__name__}"
    allowed, required = OUTBOUND_SHAPES[msg["type"]]
    kind = msg["type"]
    if set(msg) - allowed:
        return f"type: {kind}, unexpected fields: {sorted(set(msg) - allowed)}"
    if required - set(msg):
        return f"type: {kind}, missing fields: {sorted(required - set(msg))}"
    if kind == "text" and (not isinstance(msg["token"], str) or not isinstance(msg.get("last", False), bool)):
        return "type: text, token must be a string and last a boolean"
    if kind == "end" and "handoffData" in msg and not isinstance(msg["handoffData"], str):
        return "type: end, handoffData must be a string"
    if kind == "language":
        if not (msg.get("ttsLanguage") or msg.get("transcriptionLanguage")):
            return "type: language, needs ttsLanguage or transcriptionLanguage"
        if (msg.get("hints") or msg.get("transcriptionProvider") or msg.get("speechModel")) \
                and not msg.get("transcriptionLanguage"):
            return "type: language, hints / transcriptionProvider / speechModel need transcriptionLanguage"
        if (msg.get("ttsProvider") or msg.get("voice")) and not msg.get("ttsLanguage"):
            return "type: language, ttsProvider / voice need ttsLanguage"
        if declared is not None:
            tts, stt = msg.get("ttsLanguage"), msg.get("transcriptionLanguage")
            if tts and tts not in declared and not (msg.get("ttsProvider") and msg.get("voice")):
                return f"type: language, no TTS settings for {tts} (not declared as <Language> in the TwiML)"
            if stt and stt not in declared and not (msg.get("transcriptionProvider") and msg.get("speechModel")):
                return f"type: language, no STT settings for {stt} (not declared as <Language> in the TwiML)"
    if kind == "text" and declared is not None and msg.get("lang") and msg["lang"] not in declared:
        return f"type: text, code: 64106, no TTS settings for lang {msg['lang']}"
    return None


def speech_s(text: str) -> float:
    return max(0.4, len(text.split()) / WORDS_PER_SECOND)


# ------------------------------------------------------------------ scripted calls
# Each step is one caller action:
#   say     what the caller says. `heard` is what speech-to-text returned (default: the same).
#           `heard` may be a list: the recogniser cut the sentence into several final prompts.
#   barge   like say, but the caller starts talking after `after_words` words of the agent's
#           current reply: Twilio stops the audio, sends `interrupt`, then the `prompt`.
#   dtmf    keys pressed on the keypad, one `dtmf` message per key. `after_words` presses the
#           first key while the agent is still speaking. `reply=False`: no answer expected.
#   hangup  the caller hangs up: the socket closes without an `end` from the app.
# `lang` on a step is the language the caller speaks in (default en-US). It picks the voice
# when a recording is made and, when the TwiML turned on automatic detection
# (transcriptionLanguage="multi"), the primary tag the recogniser puts on the prompt.


def _in(lang: str, steps: list[dict]) -> list[dict]:
    return [{**st, "lang": lang} for st in steps]


_GERMAN_BOOKING = _in("de-DE", [
    # Spoken to an English recogniser: "Deutsch" is in the TwiML hints, so it comes through.
    {"say": "Deutsch, bitte.", "heard": "deutsch bitte"},
    {"say": "Vom zwölften bis fünfzehnten März, zwei Erwachsene und unsere Tochter, sie ist sieben.",
     "heard": "vom 12. bis 15. März zwei Erwachsene und unsere Tochter sie ist 7"},
    {"barge": "Ja, ja, buchen Sie", "after_words": 9},
    {"say": "Ja, gerne"},
    {"say": "Mein Name ist Jonas Weber"},
    {"say": "Plus vier neun, eins fünf eins, zwei drei vier fünf, sechs sieben acht neun",
     "heard": "+49 151 2345 6789"},
    {"say": "Ja, das stimmt"},
])

SCENARIOS: dict[str, list[dict]] = {
    # A whole booking: mispronounced/misrecognised dates, a blind "yes" over the quote, a
    # phone number cut in two by the recogniser.
    "booking": [
        {"say": "Hi, I'd like a room from March twelfth to the fifteenth",
         "heard": "hi i'd like a room from march twelve to the fifteen"},
        {"say": "Two adults and our daughter, she's seven", "heard": "to adults and our daughter she's seven"},
        {"barge": "Yes, yes, book it", "after_words": 9},
        {"say": "Yes please"},
        {"say": "It's Alex Morgan"},
        {"say": "Five five five, two zero one, four four seven seven",
         "heard": ["five five five two zero one", "four four seven seven"]},
        {"say": "Yes"},
    ],
    # Barge-in in the middle of the quote sentence, before the price was spoken.
    "barge_in": [
        {"say": "Two adults from May third for two nights", "heard": "two adults from May 3rd for 2 nights"},
        {"barge": "Yeah go ahead", "after_words": 7},
        {"say": "Yes"},
        {"say": "Sam Lee"},
        {"say": "No thanks, bye"},
    ],
    # Caller presses 0 while the agent is still asking a question -> front desk.
    "dtmf_handoff": [
        {"say": "Two adults from May third for two nights", "heard": "two adults from May 3rd for 2 nights"},
        {"dtmf": "0", "after_words": 6},
    ],
    # After pressing 0 the caller keeps talking over the "one moment" line. The transfer must survive.
    "handoff_then_talk": [
        {"say": "I want to book a room"},
        {"dtmf": "0"},
        {"barge": "Hello? Are you still there?", "after_words": 4},
    ],
    # The recogniser cuts one sentence into two final prompts, and returns one empty transcript.
    "partial_asr": [
        {"say": "Two adults from March", "heard": "two adults from march"},
        {"say": "the twelfth to the fifteenth", "heard": "the twelve to the fifteen"},
        {"say": "(line noise)", "heard": "", "reply": False},
        {"say": "Yes"},
        {"say": "Dana Reyes"},
        {"dtmf": "5552014477#"},
        {"say": "Yes that's right"},
    ],
    # Caller hangs up in the middle of the quote.
    "hangup": [
        {"say": "Two adults from May third for two nights", "heard": "two adults from May 3rd for 2 nights"},
        {"hangup": True, "after_words": 5},
    ],
    # Short call for the SIMULATED recording: wrong transcript, barge-in, then 0 for the front desk.
    "recording": [
        {"say": "Hi, I'd like a room from March twelfth to the fifteenth",
         "heard": "hi i'd like a room from march twelve to the fifteen"},
        {"say": "Two adults and our daughter, she's seven", "heard": "to adults and our daughter she's seven"},
        {"barge": "Yes, yes, book it", "after_words": 9},
        {"say": "Yes please"},
        {"say": "It's Alex Morgan"},
        {"dtmf": "0", "after_words": 7},
    ],
    # The quote was heard in full, but the caller asks for the price again.
    "price_reask": [
        {"say": "Two adults from May third for two nights", "heard": "two adults from May 3rd for 2 nights"},
        {"say": "Sorry, how much was it?", "heard": "sorry how much was it"},
        {"say": "No thanks, bye"},
    ],
}
SCENARIOS.update({
    # A German caller: asks for German, books in German (blind "ja" over the quote included), and
    # gets the hold. The confirmation message is rendered on the dashboard, in German.
    "german": _GERMAN_BOOKING,
    # The same call for the SIMULATED recording.
    "recording_de": _GERMAN_BOOKING,
    # A German caller asks something that is not on the fact card, then presses 0: the front
    # desk gets a handoff card with the open question.
    "german_handoff": _in("de-DE", [
        {"say": "Deutsch, bitte.", "heard": "deutsch bitte"},
        {"say": "Vom zwölften bis fünfzehnten März, zwei Erwachsene", "heard": "vom 12. bis 15. März zwei Erwachsene"},
        {"say": "Haben Sie eine Sauna?", "heard": "haben Sie eine Sauna"},
        {"dtmf": "0", "after_words": 6},
    ]),
    # No request: the first sentence is simply German. On a real line this needs automatic
    # detection (LANGUAGE_DETECTION=multi), which transcribes it as German and tags it "de".
    "german_auto": _in("de-DE", [
        {"say": "Guten Tag, ich möchte ein Zimmer vom dritten Mai für zwei Nächte",
         "heard": "Guten Tag ich möchte ein Zimmer vom 3. Mai für 2 Nächte"},
        {"say": "Zwei Erwachsene", "heard": "zwei Erwachsene"},
        {"say": "Nein danke, auf Wiederhören", "heard": "nein danke auf Wiederhören"},
    ]),
    # A Turkish caller: asks for Turkish, books, keys the phone number in.
    "turkish": _in("tr-TR", [
        {"say": "Türkçe lütfen", "heard": "türkçe lütfen"},
        {"say": "On iki Mart'tan on beş Mart'a kadar, iki yetişkin", "heard": "12 Mart'tan 15 Mart'a kadar iki yetişkin"},
        {"say": "Evet, ayırın"},
        {"say": "Adım Ayşe Yılmaz"},
        {"dtmf": "5552014477#"},
        {"say": "Evet, doğru"},
    ]),
})
BENCH_ORDER = ["booking", "barge_in", "dtmf_handoff", "partial_asr"]
# Words that show the app is about to end the session (same list the dialog's closing lines use).
CLOSING_MARKERS = ("goodbye", "connect", "auf wiederhören", "verbinde", "iyi günler", "hoşça kalın", "bağlıyorum")


@dataclass
class Turn:
    role: str                    # caller | agent | twilio
    text: str
    t: float                     # seconds since the call started
    via: str = "speech"
    said: str | None = None      # what the caller really said, when the transcript differs
    lang: str = "en-US"          # language the line is spoken in


@dataclass
class CallResult:
    scenario: str
    call_sid: str
    twiml: str = ""
    relay_attrs: dict = field(default_factory=dict)
    turns: list[Turn] = field(default_factory=list)
    app_messages: list[dict] = field(default_factory=list)
    protocol_errors: list[str] = field(default_factory=list)
    client_latency_ms: list[float] = field(default_factory=list)
    end: dict | None = None
    handoff: dict | None = None
    action_status: int | None = None
    action_twiml: str = ""
    closed_by: str = ""          # app_end | caller_hangup | script_done
    timeline: list[dict] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)      # each language the app switched the session to

    @property
    def agent_lines(self) -> list[str]:
        return [t.text for t in self.turns if t.role == "agent"]


class NoReply(AssertionError):
    pass


class RelaySimulator:
    """One simulated inbound call. `time_scale` 1.0 = speech takes real time, 0 = no waiting
    (protocol order is kept). `voice` (see scripts/record_simulated_call.py) supplies real
    clip lengths so that the timing of a recording matches its audio."""

    def __init__(self, base_url: str, auth_token: str = TEST_AUTH_TOKEN, public_host: str = SIM_PUBLIC_HOST,
                 time_scale: float = 1.0, voice=None, reply_timeout: float = 8.0, end_timeout: float = 40.0):
        self.base = base_url.rstrip("/")
        self.token, self.host = auth_token, public_host
        self.scale, self.voice = time_scale, voice
        self.reply_timeout, self.end_timeout = reply_timeout, end_timeout
        self.fwd = {"X-Forwarded-Host": public_host, "X-Forwarded-Proto": "https"}

    # ---- helpers
    async def _sleep(self, seconds: float) -> None:
        if seconds > 0 and self.scale > 0:
            await asyncio.sleep(seconds * self.scale)

    def _now(self) -> float:
        return time.perf_counter() - self.t0

    async def _clip(self, role: str, text: str, lang: str = "en-US") -> float:
        """Length of the spoken line in seconds (a real clip when recording, else an estimate).
        Synthesis runs in a thread so the socket keeps answering pings meanwhile."""
        if not self.voice:
            return speech_s(text)
        return await asyncio.to_thread(self.voice.clip, role, text, None, lang)

    def _mark(self, kind: str, role: str, text: str, start: float, cut: float | None = None,
              lang: str = "en-US") -> None:
        self.res.timeline.append({"kind": kind, "role": role, "text": text, "start": round(start, 3), "lang": lang,
                                  "cut": None if cut is None else round(cut, 3), "wall": self.wall0 + start})

    async def _reader(self) -> None:
        try:
            async for raw in self.ws:
                t = self._now()
                try:
                    msg = json.loads(raw)
                except (TypeError, ValueError):
                    msg = raw
                problem = validate_outbound(msg, self.declared)
                if not problem and self.res.end is not None:
                    problem = f"type: {msg['type']}, sent after end"
                if problem:
                    self.res.protocol_errors.append(problem)
                    await self.ws.send(json.dumps({"type": "error", "description":
                                                   f"Invalid message received, code: 64107, {problem}"}))
                    continue
                self.res.app_messages.append(msg)
                if msg["type"] == "language":
                    # As Twilio does: speech-to-text and text-to-speech change for the rest of the session.
                    self.tts_lang = msg.get("ttsLanguage") or self.tts_lang
                    self.stt_lang = msg.get("transcriptionLanguage") or self.stt_lang
                    self.res.languages.append(self.tts_lang)
                    self.res.turns.append(Turn("twilio", f"language switched: speech-to-text {self.stt_lang}, "
                                                         f"text-to-speech {self.tts_lang}", t, via="language"))
                if msg["type"] == "end":
                    self._on_end(msg)             # Twilio stops delivering caller input from here on
                await self.inbox.put((t, msg))
        except websockets.ConnectionClosed:
            pass
        await self.inbox.put((self._now(), None))

    async def _collect_reply(self, t_sent: float | None) -> tuple[str, float] | None:
        """Read `text` tokens up to the one marked last. Returns (text, time of first token),
        or None when the app ended the session instead of answering."""
        out, t_first = [], None
        while True:
            try:
                t, msg = await asyncio.wait_for(self.inbox.get(), 0.5 if self.res.end and not out else self.reply_timeout)
            except asyncio.TimeoutError:
                if self.res.end is not None:
                    return None
                raise NoReply(f"no reply from the app within {self.reply_timeout}s") from None
            if msg is None:
                if self.res.end is not None:
                    return None
                raise NoReply("the app closed the socket instead of replying")
            if msg["type"] != "text":
                continue
            if t_first is None:
                t_first = t
                if t_sent is not None:
                    self.res.client_latency_ms.append(round((t - t_sent) * 1000, 2))
            out.append(msg["token"])
            if msg.get("last"):
                return "".join(out), t_first

    def _on_end(self, msg: dict) -> None:
        if self.res.end is None:
            self.res.end = msg
            try:
                self.res.handoff = json.loads(msg.get("handoffData") or "{}")
            except ValueError:
                self.res.protocol_errors.append("end.handoffData is not JSON")

    async def _agent_says(self, text: str, t_first: float) -> None:
        """Bookkeeping for one agent reply; playback is awaited (or cut) by the next step."""
        lang = self.tts_lang
        self.res.turns.append(Turn("agent", text, t_first, lang=lang))
        self.play_text = text
        self.play_start = t_first + TTS_START_S
        self.play_len = await self._clip("agent", text, lang)
        self.play_mark = len(self.res.timeline)
        self._mark("speech", "agent", text, self.play_start, lang=lang)

    async def _wait_playback(self, words: int | None = None) -> tuple[str, int]:
        """Wait until the agent's audio has finished, or only until `words` words were spoken.
        Returns what was audible so far and for how many milliseconds."""
        all_words = self.play_text.split()
        frac = 1.0 if words is None or not all_words else min(1.0, words / len(all_words))
        target = self.play_start + self.play_len * frac
        await self._sleep(target - self._now())
        heard = " ".join(all_words[:max(1, round(len(all_words) * frac))]) if frac < 1 else self.play_text
        return heard, int(self.play_len * frac * 1000)

    async def _interrupt(self, heard: str, ms: int) -> None:
        cut = self._now() if self.scale > 0 else self.play_start + ms / 1000
        self.res.timeline[self.play_mark]["cut"] = round(cut, 3)
        await self.ws.send(json.dumps({"type": "interrupt", "utteranceUntilInterrupt": heard,
                                       "durationUntilInterruptMs": ms}))
        self.res.turns.append(Turn("twilio", f"interrupt after {ms} ms: “{heard}”", self._now(), via="interrupt"))

    async def _prompt(self, transcript: str, said: str, expect_reply: bool = True, spoken: str = "en-US") -> None:
        t_sent = self._now()
        # `lang` on a prompt: with a fixed transcription language Twilio echoes that language;
        # with automatic detection ("multi") it is the primary tag of what was detected.
        lang = spoken.split("-")[0] if self.stt_lang == "multi" else self.stt_lang
        await self.ws.send(json.dumps({"type": "prompt", "voicePrompt": transcript, "lang": lang, "last": True}))
        self.res.turns.append(Turn("caller", transcript, t_sent, said=said if said != transcript else None,
                                   lang=spoken))
        if expect_reply and (got := await self._collect_reply(t_sent)):
            await self._agent_says(*got)

    # ---- the call
    async def run(self, name: str, steps: list[dict] | None = None) -> CallResult:
        steps = SCENARIOS[name] if steps is None else steps
        sid = "CASIM" + uuid.uuid4().hex[:27]
        self.res = res = CallResult(name, sid)
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.t0, self.wall0 = time.perf_counter(), time.time()
        if self.voice:
            for st in steps:                      # synthesise caller lines before the clock matters
                if st.get("say") or st.get("barge"):
                    self.voice.clip("caller", st.get("say") or st["barge"], None, st.get("lang", "en-US"))
            self.t0, self.wall0 = time.perf_counter(), time.time()

        call = {"CallSid": sid, "AccountSid": "AC" + "0" * 32, "From": SIM_FROM, "To": SIM_TO,
                "CallStatus": "ringing", "Direction": "inbound", "ApiVersion": "2010-04-01"}
        async with httpx.AsyncClient(timeout=10) as http:
            # 1. voice webhook, signed like Twilio signs it
            url = f"https://{self.host}/voice"
            r = await http.post(f"{self.base}/voice", data=call,
                                headers={**self.fwd, "X-Twilio-Signature": sign(self.token, url, call)})
            r.raise_for_status()
            res.twiml = r.text
            connect = ET.fromstring(r.text).find("Connect")
            relay = connect.find("ConversationRelay")
            res.relay_attrs = dict(relay.attrib)
            base = relay.attrib.get("language", "en-US")
            self.declared = {base} | {el.attrib["code"] for el in relay.findall("Language")}
            self.tts_lang = relay.attrib.get("ttsLanguage", base)
            self.stt_lang = relay.attrib.get("transcriptionLanguage", base)
            ws_url, action_url = relay.attrib["url"], connect.attrib["action"]
            path = ws_url.split(self.host, 1)[1]

            # 2. WebSocket handshake with X-Twilio-Signature over the wss:// URL from the TwiML
            local_ws = self.base.replace("http", "ws", 1) + path
            headers = {**self.fwd, "X-Twilio-Signature": sign(self.token, ws_url)}
            started = time.perf_counter()
            async with websockets.connect(local_ws, additional_headers=headers, open_timeout=10,
                                          ping_interval=None) as ws:
                self.ws = ws
                reader = asyncio.create_task(self._reader())
                # 3. setup. customParameters is what a <Parameter> in the TwiML would carry; the
                #    simulator marks itself so the dashboard never shows this as a live call.
                await ws.send(json.dumps({
                    "type": "setup", "sessionId": "VX" + uuid.uuid4().hex, "accountSid": call["AccountSid"],
                    "parentCallSid": "", "callSid": sid, "from": SIM_FROM, "to": SIM_TO, "forwardedFrom": "",
                    "callType": "PSTN", "callerName": "", "direction": "inbound", "callStatus": "RINGING",
                    "customParameters": {"simulated": "true"}}))
                # Twilio itself speaks welcomeGreeting from the TwiML; the app sends no token for it.
                await self._agent_says(relay.attrib.get("welcomeGreeting", ""), self._now())
                try:
                    await self._play(steps)
                    if res.closed_by != "caller_hangup":
                        await self._await_end()
                finally:
                    await ws.close()
                    await reader
            # 5. <Connect> action callback (Twilio sends it when the session ends)
            form = {"CallSid": sid, "AccountSid": call["AccountSid"], "From": SIM_FROM, "To": SIM_TO,
                    "SessionId": "VX" + sid[2:], "SessionStatus": "ended" if res.end else "completed",
                    "SessionDuration": str(int(time.perf_counter() - started)),
                    "CallStatus": "in-progress" if res.end else "completed"}
            if res.end and res.end.get("handoffData"):
                form["HandoffData"] = res.end["handoffData"]
            a = await http.post(self.base + action_url.split(self.host, 1)[1], data=form,
                                headers={**self.fwd, "X-Twilio-Signature": sign(self.token, action_url, form)})
            res.action_status, res.action_twiml = a.status_code, a.text
        return res

    async def _play(self, steps: list[dict]) -> None:
        res = self.res
        for st in steps:
            if res.end is not None:
                break                                            # the app ended the session
            if st.get("hangup"):
                await self._wait_playback(st.get("after_words"))
                res.closed_by = "caller_hangup"
                res.turns.append(Turn("twilio", "caller hung up", self._now(), via="hangup"))
                return
            if "dtmf" in st:
                heard, ms = await self._wait_playback(st.get("after_words"))
                if st.get("after_words"):
                    await self._interrupt(heard, ms)             # a key press stops the audio too
                else:
                    await self._sleep(0.4)
                t_sent = None
                for i, digit in enumerate(st["dtmf"]):
                    if i:
                        await self._sleep(0.22)
                    t_sent = self._now()
                    self._mark("dtmf", "caller", digit, t_sent)
                    await self.ws.send(json.dumps({"type": "dtmf", "digit": digit}))
                res.turns.append(Turn("caller", st["dtmf"], t_sent, via="dtmf"))
                if st.get("reply", True) and (got := await self._collect_reply(t_sent)):
                    await self._agent_says(*got)
                continue
            said = st.get("say") or st["barge"]
            heard_as = st.get("heard", said)
            parts = heard_as if isinstance(heard_as, list) else [heard_as]
            spoken = st.get("lang", "en-US")
            clip = await self._clip("caller", said, spoken)
            if "barge" in st:
                heard, ms = await self._wait_playback(st.get("after_words", 5))
                self._mark("speech", "caller", said, self._now(), lang=spoken)
                await self._sleep(BARGE_DETECT_S)
                await self._interrupt(heard, ms + int(BARGE_DETECT_S * 1000 * (1 if self.scale else 0)))
                await self._sleep(clip - BARGE_DETECT_S + ASR_FINAL_S)
            else:
                await self._wait_playback()
                await self._sleep(0.35)                          # the caller takes a breath
                self._mark("speech", "caller", said, self._now(), lang=spoken)
                await self._sleep(clip / len(parts) + ASR_FINAL_S)
            for i, part in enumerate(parts):
                if res.end is not None:
                    break                                        # session over: Twilio drops the speech
                if i:
                    # The recogniser finalised early; the rest of the sentence follows while the
                    # app is already answering the first part.
                    await self._sleep(clip / len(parts))
                    await self._interrupt(*await self._wait_playback(1))
                await self._prompt(part, said, expect_reply=st.get("reply", True), spoken=spoken)
        res.closed_by = "script_done"

    async def _await_end(self) -> None:
        """Let the last reply play out. If the app ends the session, record it."""
        res = self.res
        await self._wait_playback()
        deadline = time.perf_counter() + (self.end_timeout if res.agent_lines and self._expects_end() else 0.3)
        while res.end is None and time.perf_counter() < deadline:
            try:
                _, msg = await asyncio.wait_for(self.inbox.get(), 0.1)
            except asyncio.TimeoutError:
                continue
            if msg is None:
                break
        if res.end is not None:
            res.closed_by = "app_end"

    def _expects_end(self) -> bool:
        last = self.res.agent_lines[-1].replace("İ", "i").lower()      # "İyi günler": dotted capital I
        return any(marker in last for marker in CLOSING_MARKERS)


# ------------------------------------------------------------------ local server + benchmark
class LocalServer:
    """The real app under uvicorn on a free local port, in a thread, with signature checking on."""

    def __init__(self, auth_token: str = TEST_AUTH_TOKEN):
        import uvicorn
        self._env = {k: os.environ.get(k) for k in ("TWILIO_AUTH_TOKEN", "PUBLIC_HOST", "VALIDATE_TWILIO_SIGNATURE")}
        os.environ["TWILIO_AUTH_TOKEN"] = auth_token
        os.environ.pop("PUBLIC_HOST", None)
        os.environ["VALIDATE_TWILIO_SIGNATURE"] = "on"
        from . import app as app_module
        self.app_module = app_module
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(app_module.app, host="127.0.0.1", port=self.port,
                                                    log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.url = f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "LocalServer":
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("local server did not start")
            time.sleep(0.02)
        return self

    def __exit__(self, *exc) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)
        for key, old in self._env.items():          # leave the process environment as it was
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


def percentile(values: list[float], p: float) -> float:
    """Nearest-rank percentile (the same rule the dashboard uses)."""
    s = sorted(values)
    return s[min(len(s) - 1, max(0, math.ceil(len(s) * p) - 1))]


async def bench(calls: int) -> dict:
    """Run `calls` simulated calls one after another against a local server and collect the
    app's own latency events (final prompt or key received -> first text token sent)."""
    os.environ["CONCIERGE_LLM"] = "off"
    with LocalServer() as srv:
        # The app waits for its closing sentence to be spoken before `end`. Nobody is listening
        # here, so that wait is shortened; it is not part of the measured latency.
        srv.app_module.speech_seconds = lambda text: 0.2
        hub = srv.app_module.hub
        hub.events.clear()
        sids, client = [], []
        for i in range(calls):
            sim = RelaySimulator(srv.url, time_scale=0, end_timeout=30)
            res = await sim.run(BENCH_ORDER[i % len(BENCH_ORDER)])
            assert not res.protocol_errors, res.protocol_errors
            sids.append(res.call_sid)
            client += res.client_latency_ms
        server = [e["e2e_ms"] for e in hub.events
                  if e["event"] == "latency" and e["session"] in sids and e.get("e2e_ms") is not None]
    return {"calls": calls, "turns": len(server),
            "server_p50_ms": percentile(server, 0.50), "server_p95_ms": percentile(server, 0.95),
            "server_max_ms": max(server),
            "client_p50_ms": percentile(client, 0.50), "client_p95_ms": percentile(client, 0.95)}


def print_call(res: CallResult) -> None:
    print(f"\nSIMULATED CALL ({res.scenario}) {res.call_sid}: not a real phone call")
    for t in res.turns:
        tag = {"caller": "CALLER", "agent": " AGENT", "twilio": "  (sim)"}[t.role]
        extra = f"   [said: {t.said}]" if t.said else ("   [keypad]" if t.via == "dtmf" else "")
        print(f"  {t.t:7.2f}s {tag}: {t.text}{extra}")
    end = dict(res.handoff or {})
    card = end.pop("handoff", None)
    print(f"  closed by: {res.closed_by}; end: {end or None}; action: HTTP {res.action_status}")
    if card:
        print(f"  FRONT-DESK HANDOFF CARD: {card['summary']}")
    if res.protocol_errors:
        print("  PROTOCOL ERRORS:", res.protocol_errors)


def main() -> None:
    ap = argparse.ArgumentParser(description="SIMULATED Twilio ConversationRelay caller (local, no Twilio).")
    ap.add_argument("--scenario", default="booking", choices=sorted(SCENARIOS))
    ap.add_argument("--url", help="base URL of a running app; it must use the same test auth token "
                                  "(TWILIO_AUTH_TOKEN) or have validation off. Default: start one.")
    ap.add_argument("--token", default=os.getenv("SIM_AUTH_TOKEN", TEST_AUTH_TOKEN))
    ap.add_argument("--fast", action="store_true", help="no speech timing")
    ap.add_argument("--bench", type=int, metavar="N", help="run N calls and print latency percentiles")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    if a.list:
        for name, steps in SCENARIOS.items():
            print(f"{name}: {len(steps)} caller steps")
        return
    if a.bench:
        print(json.dumps(asyncio.run(bench(a.bench)), indent=2))
        return
    scale = 0 if a.fast else 1.0
    if a.url:
        print_call(asyncio.run(RelaySimulator(a.url, a.token, time_scale=scale).run(a.scenario)))
    else:
        os.environ.setdefault("CONCIERGE_LLM", "off")
        with LocalServer(a.token) as srv:
            print_call(asyncio.run(RelaySimulator(srv.url, a.token, time_scale=scale).run(a.scenario)))


if __name__ == "__main__":
    main()
