"""Make docs/video/draft/simulated-call.mp4: a SIMULATED call, not a real one.

What is in the file:
  * audio: the caller, the agent and the opening notice are all synthetic voices from Google
    Cloud Text-to-Speech (Chirp 3 HD), one voice per role. The agent audio is that service
    reading the text the app sent; it is not Twilio's text-to-speech and not a phone line.
    `--tts say` uses the macOS `say` voices instead (no network, lower quality).
  * video: the app's own dashboard, captured with Playwright (about five screenshots a
    second) while concierge/relay_sim.py plays Twilio's side of the call against a local
    server. A banner on the page and the dashboard badge both say SIMULATED.
Nothing here goes through Twilio or a phone network.

Needs: a Google Cloud API key with Text-to-Speech enabled (file named by GCP_TTS_KEY_FILE,
sent in the x-goog-api-key header, never printed), Node with Playwright (NODE_PATH or
PLAYWRIGHT_NODE_MODULES pointing at a node_modules that has `playwright` and its Chromium), and
a full ffmpeg (FFMPEG=/path/to/ffmpeg, on PATH, or the one bundled with `imageio_ffmpeg`).
Clips are cached in .cache/tts so a second run sends no new requests; .cache/tts/usage.json
counts every request and character that was sent.

    .venv/bin/python scripts/record_simulated_call.py [--scenario recording] [--tts google|say]
    .venv/bin/python scripts/record_simulated_call.py --scenario recording_de   # German caller
    .venv/bin/python scripts/record_simulated_call.py --samples   # short voice comparison clips
"""
from __future__ import annotations

import argparse
import array
import asyncio
import base64
import hashlib
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from concierge.relay_sim import SCENARIOS, TEST_AUTH_TOKEN, LocalServer, RelaySimulator  # noqa: E402

RATE = 24000
SAY_VOICES = {"agent": "Samantha", "caller": "Daniel", "notice": "Kathy"}
# macOS voices for the other languages (they must be installed in System Settings > Spoken Content).
SAY_VOICES_BY_LANG = {"de-DE": {"agent": "Anna", "caller": "Markus"}, "tr-TR": {"agent": "Yelda", "caller": "Yelda"}}
# One Chirp 3 HD voice per role, so the three speakers are easy to tell apart. The same two
# voices exist for German and Turkish: when the app switches language, the agent keeps her
# voice and changes language, as one multilingual voice would on a real line.
GOOGLE_VOICES = {"agent": "en-US-Chirp3-HD-Aoede", "caller": "en-US-Chirp3-HD-Puck",
                 "notice": "en-US-Chirp3-HD-Charon"}
SPOKEN_LANGS = ("en-US", "de-DE", "tr-TR")
SAMPLE_VOICES = {"agent": ["en-US-Chirp3-HD-Aoede", "en-US-Chirp3-HD-Kore"],
                 "caller": ["en-US-Chirp3-HD-Puck", "en-US-Chirp3-HD-Charon"]}
TTS_URL = "https://texttospeech.googleapis.com/v1/text:synthesize"
KEY_FILE = Path(os.getenv("GCP_TTS_KEY_FILE", "~/.config/gcp/sesmotor-v2.key")).expanduser()
CACHE = ROOT / ".cache" / "tts"
NOTICE = ("This is a simulated call. The voices are synthetic, and a local script plays the phone "
          "network's part. It is not a real phone call.")
OUT = ROOT / "docs" / "video" / "draft"


def google_tts(voice: str, text: str, path: Path) -> None:
    """One synthesize request -> 16-bit mono WAV at RATE. Any billing, quota or permission
    error stops the whole run: nothing is retried and nothing on the account is changed."""
    # A Chirp 3 HD voice name starts with its language code ("de-DE-Chirp3-HD-Aoede").
    body = json.dumps({"input": {"text": text}, "voice": {"languageCode": "-".join(voice.split("-")[:2]), "name": voice},
                       "audioConfig": {"audioEncoding": "LINEAR16", "sampleRateHertz": RATE}}).encode()
    r = httpx.post(TTS_URL, content=body, timeout=60, headers={
        "x-goog-api-key": KEY_FILE.read_text().strip(), "content-type": "application/json"})
    usage_file = CACHE / "usage.json"                            # every request that reached Google counts
    usage = json.loads(usage_file.read_text()) if usage_file.exists() else {"requests": 0, "characters": 0, "log": []}
    usage["requests"] += 1
    usage["characters"] += len(text)
    usage["log"].append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "voice": voice, "characters": len(text),
                         "http": r.status_code})
    usage_file.write_text(json.dumps(usage, indent=1))
    if r.status_code != 200:
        try:
            err = r.json().get("error", {})
        except ValueError:
            err = {}
        sys.exit(f"Google TTS stopped the run: HTTP {r.status_code} {err.get('status', '')}: "
                 f"{str(err.get('message', ''))[:300]}\nNothing was retried. Billing is not to be enabled for this.")
    audio = base64.b64decode(r.json()["audioContent"])
    path.write_bytes(audio)


class Voice:
    """Speech clips, cached on disk by (voice, text). clip() returns the clip length in seconds."""

    def __init__(self, engine: str = "google"):
        self.engine = engine
        self.voices = GOOGLE_VOICES if engine == "google" else SAY_VOICES
        CACHE.mkdir(parents=True, exist_ok=True)
        self.mem: dict[tuple[str, str], array.array] = {}

    def label(self) -> str:
        return ("synthetic Google Chirp 3 HD voices" if self.engine == "google" else "synthetic macOS voices")

    def voice_for(self, role: str, lang: str | None = "en-US") -> str:
        """The voice for a role in a language. English keeps the names used so far, so the
        clips already in the cache are found again."""
        base = self.voices[role]
        if not lang or lang == "en-US" or lang not in SPOKEN_LANGS or role == "notice":
            return base
        if self.engine == "google":
            return lang + base[len("en-US"):]
        return SAY_VOICES_BY_LANG[lang][role]

    def clip(self, role: str, text: str, voice: str | None = None, lang: str | None = "en-US") -> float:
        return len(self.samples(role, text, voice, lang)) / RATE

    def path(self, role: str, text: str, voice: str | None = None, lang: str | None = "en-US") -> Path:
        voice = voice or self.voice_for(role, lang)
        path = CACHE / f"{voice}-{hashlib.sha1(text.encode()).hexdigest()[:12]}.wav"
        if not path.exists():
            if self.engine == "google":
                google_tts(voice, text, path)
            else:
                subprocess.run(["say", "-v", voice, "-o", str(path), f"--data-format=LEI16@{RATE}", text], check=True)
        return path

    def samples(self, role: str, text: str, voice: str | None = None, lang: str | None = "en-US") -> array.array:
        key = (voice or self.voice_for(role, lang), text)
        if key not in self.mem:
            with wave.open(str(self.path(role, text, voice, lang))) as w:
                if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (RATE, 1, 2):
                    sys.exit(f"unexpected audio format from {key[0]}")
                a = array.array("h")
                a.frombytes(w.readframes(w.getnframes()))
            # 0.85: Chirp clips peak at full scale; leave headroom for the moments two voices overlap
            self.mem[key] = array.array("h", (int(v * 0.85) for v in trim(a)))
        return array.array("h", self.mem[key])                   # a copy: mix() fades cut clips in place


def trim(a: array.array, floor: int = 260, pad: float = 0.06) -> array.array:
    """Drop leading and trailing near-silence so a clip's length is its spoken length."""
    first = next((i for i, v in enumerate(a) if abs(v) > floor), 0)
    last = next((i for i in range(len(a) - 1, -1, -1) if abs(a[i]) > floor), len(a) - 1)
    return a[max(0, first - int(pad * RATE)): min(len(a), last + int(pad * RATE))]


def level(a: array.array) -> tuple[float, float]:
    """(RMS, peak) in dBFS."""
    rms = math.sqrt(sum(v * v for v in a) / max(1, len(a)))
    return 20 * math.log10(max(rms, 1) / 32768), 20 * math.log10(max(1, max(abs(v) for v in a)) / 32768)


def write_wav(path: Path, a: array.array) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(a.tobytes())


def make_samples() -> None:
    """At most four short clips (two agent voices, two caller voices) for choosing by ear."""
    from concierge.fsm import WELCOME
    voice, out = Voice("google"), OUT / "voice-samples"
    out.mkdir(parents=True, exist_ok=True)
    texts = {"agent": WELCOME, "caller": SCENARIOS["recording"][0]["say"]}
    for role, names in SAMPLE_VOICES.items():
        for name in names:
            a = voice.samples(role, texts[role], name)
            write_wav(out / f"{role}-{name.split('-')[-1]}.wav", a)
            rms, peak = level(a)
            words = len(texts[role].split())
            print(f"{role:6} {name:26} {len(a) / RATE:5.2f}s  {words / (len(a) / RATE) * 60:4.0f} wpm  "
                  f"rms {rms:5.1f} dBFS  peak {peak:5.1f} dBFS")


def dtmf_tone(digit: str, seconds: float = 0.2) -> array.array:
    rows = {"1": 697, "2": 697, "3": 697, "4": 770, "5": 770, "6": 770, "7": 852, "8": 852, "9": 852,
            "*": 941, "0": 941, "#": 941}
    cols = {"1": 1209, "4": 1209, "7": 1209, "*": 1209, "2": 1336, "5": 1336, "8": 1336, "0": 1336,
            "3": 1477, "6": 1477, "9": 1477, "#": 1477}
    lo, hi = rows[digit], cols[digit]
    return array.array("h", (int(9000 * (math.sin(2 * math.pi * lo * i / RATE) + math.sin(2 * math.pi * hi * i / RATE)))
                             for i in range(int(seconds * RATE))))


def mix(track: array.array, clip: array.array, at: float, cut_after: float | None = None) -> None:
    if cut_after is not None:
        n = max(0, int(cut_after * RATE))
        clip = clip[:n]
        fade = min(len(clip), int(0.06 * RATE))          # short fade so the cut does not click
        for i in range(fade):
            clip[len(clip) - fade + i] = int(clip[len(clip) - fade + i] * (1 - i / fade))
    start = max(0, int(at * RATE))
    if start + len(clip) > len(track):
        track.extend([0] * (start + len(clip) - len(track)))
    for i, v in enumerate(clip):
        track[start + i] = max(-32768, min(32767, track[start + i] + v))


def find_ffmpeg() -> str:
    exe = os.getenv("FFMPEG") or shutil.which("ffmpeg")
    if not exe:
        try:
            import imageio_ffmpeg                                # ships a full ffmpeg binary
            exe = imageio_ffmpeg.get_ffmpeg_exe()
        except ImportError:
            exe = None
    if not exe:
        sys.exit("No ffmpeg found. Install one (brew install ffmpeg) or set FFMPEG=/path/to/ffmpeg.")
    return exe


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--scenario", default="recording", choices=sorted(SCENARIOS))
    ap.add_argument("--tts", default="google", choices=["google", "say"])
    ap.add_argument("--samples", action="store_true", help="only write the voice comparison clips")
    a = ap.parse_args()
    if a.samples:
        return make_samples()
    ffmpeg = find_ffmpeg()
    node_modules = os.getenv("PLAYWRIGHT_NODE_MODULES") or os.getenv("NODE_PATH")
    if not node_modules:
        sys.exit("Set PLAYWRIGHT_NODE_MODULES to a node_modules directory that contains playwright.")
    OUT.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="simcall-"))
    # A first run without timing finds out what the agent will say (the rule path is
    # deterministic), so every clip exists before the recording starts and speech synthesis
    # never holds up the call.
    os.environ["CONCIERGE_LLM"] = "off"
    voice = Voice(a.tts)
    with LocalServer() as dry_server:
        dry = asyncio.run(RelaySimulator(dry_server.url, time_scale=0).run(a.scenario))
    voice.clip("notice", NOTICE)
    for turn in dry.turns:                                       # each agent line in the language it was sent in
        if turn.role == "agent":
            voice.clip("agent", turn.text, None, turn.lang)
    for st in SCENARIOS[a.scenario]:
        if st.get("say") or st.get("barge"):
            voice.clip("caller", st.get("say") or st["barge"], None, st.get("lang", "en-US"))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    env = {k: v for k, v in os.environ.items() if k not in ("PUBLIC_HOST", "DASHBOARD_KEY", "ANTHROPIC_API_KEY")}
    env.update(TWILIO_AUTH_TOKEN=TEST_AUTH_TOKEN, CONCIERGE_LLM="off", VALIDATE_TWILIO_SIGNATURE="on")
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "concierge.app:app", "--host", "127.0.0.1",
                               "--port", str(port), "--log-level", "warning"], cwd=ROOT, env=env)
    recorder = None
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        frames_dir = work / "frames"
        frames_dir.mkdir()
        recorder = subprocess.Popen(["node", str(ROOT / "scripts" / "record_dashboard.cjs"), base, str(frames_dir),
                                     voice.label()],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                    env={**os.environ, "NODE_PATH": node_modules})
        ready = json.loads(recorder.stdout.readline())
        video_t0 = ready["t0"] / 1000

        notice_len = voice.clip("notice", NOTICE)
        notice_at = time.time() + 0.8
        time.sleep(0.8 + notice_len + 0.6)                       # the notice plays before the call starts

        sim = RelaySimulator(base, time_scale=1.0, voice=voice, end_timeout=40)
        res = asyncio.run(sim.run(a.scenario))
        time.sleep(2.0)
        recorder.stdin.write("stop\n")
        recorder.stdin.flush()
        done = json.loads(recorder.stdout.readline())
    finally:
        server.terminate()
        if recorder and recorder.poll() is None:
            recorder.kill()
    if res.protocol_errors:
        sys.exit(f"protocol errors: {res.protocol_errors}")
    if "SIMULATED" not in (done.get("badge") or ""):
        sys.exit(f"dashboard badge did not say SIMULATED: {done.get('badge')!r}")

    # ---- audio: every clip at the moment the simulator played it
    track = array.array("h")
    mix(track, voice.samples("notice", NOTICE), notice_at - video_t0)
    for ev in res.timeline:
        at = ev["wall"] - video_t0
        if ev["kind"] == "dtmf":
            mix(track, dtmf_tone(ev["text"]), at)
        else:
            cut = None if ev["cut"] is None else ev["cut"] - ev["start"]
            mix(track, voice.samples(ev["role"], ev["text"], None, ev.get("lang")), at, cut)
    wav = work / "audio.wav"
    write_wav(wav, track)

    # ---- picture: each screenshot is shown until the next one was taken
    stamps = sorted(int(p.stem.split("-")[1]) for p in frames_dir.glob("frame-*.jpg"))
    video_end = max(done["tClose"] / 1000, video_t0 + len(track) / RATE)
    concat = work / "frames.txt"
    with concat.open("w") as f:
        for i, ms in enumerate(stamps):
            nxt = stamps[i + 1] / 1000 if i + 1 < len(stamps) else video_end
            start = video_t0 if i == 0 else ms / 1000
            f.write(f"file '{frames_dir / f'frame-{ms}.jpg'}'\nduration {max(0.04, nxt - start):.3f}\n")
        f.write(f"file '{frames_dir / f'frame-{stamps[-1]}.jpg'}'\n")
    # The English take keeps its file name; any other scenario gets its own files next to it.
    stem = "simulated-call" if a.scenario == "recording" else f"simulated-call-{a.scenario.replace('_', '-')}"
    mp4 = OUT / f"{stem}.mp4"
    title = f"SIMULATED call (local ConversationRelay simulator, {voice.label()}). Not a real phone call."
    subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(concat),
                    "-i", str(wav), "-vf", "fps=10,format=yuv420p", "-c:v", "libx264", "-preset", "slow", "-crf", "20",
                    "-c:a", "aac", "-b:a", "160k", "-af", "apad", "-shortest", "-movflags", "+faststart",
                    "-metadata", f"title={title}", "-metadata", f"comment={title}", str(mp4)], check=True)

    langs = {ev["lang"] for ev in res.timeline if ev.get("lang") not in (None, "en-US")}
    used = {voice.voice_for(ev["role"], ev["lang"]) for ev in res.timeline if ev.get("lang") in langs}
    lines = ["SIMULATED CALL. Not a real phone call.",
             f"Caller, agent and notice audio are {voice.label()}:",
             f"{', '.join(f'{r} {v}' for r, v in voice.voices.items())}"
             + (f" (in {', '.join(sorted(langs))} the same voices: {', '.join(sorted(used))})." if langs else "."),
             "The agent audio is not Twilio's text-to-speech. Twilio's side of the call (webhook, signed",
             "WebSocket handshake, setup / prompt / interrupt / dtmf messages) is played by concierge/relay_sim.py",
             "against a local server. No phone network and no Twilio service are involved.",
             f"Scenario: {a.scenario}. Recorded {time.strftime('%Y-%m-%d')}. Times are seconds from call start.", ""]
    for t in res.turns:
        who = {"caller": "CALLER", "agent": "AGENT ", "twilio": "(sim) "}[t.role]
        note = f"   [caller said: {t.said}]" if t.said else ("   [keypad]" if t.via == "dtmf" else "")
        lines.append(f"{t.t:6.1f}s  {who}  {t.text}{note}")
    lines += ["", f"Session ended by: {res.closed_by}. Handoff data reason: {(res.handoff or {}).get('reason')}.",
              f"<Connect> action answered HTTP {res.action_status}."]
    (OUT / f"{stem}.transcript.txt").write_text("\n".join(lines) + "\n")
    shutil.rmtree(work, ignore_errors=True)
    print(f"wrote {mp4} ({mp4.stat().st_size // 1024} kB), badge: {done['badge']!r}, "
          f"{len(stamps)} frames over {done['tClose'] / 1000 - video_t0:.1f}s, audio {len(track) / RATE:.1f}s")


if __name__ == "__main__":
    main()
