// In-browser engine for the judge demo: the app's own Python files (copied unmodified into
// engine/concierge/, listed with their SHA-256 in data/engine.json) running under Pyodide.
// The model is off (no key, no network): the deterministic FSM, NLU, price engine, handoff
// card, confirmation renderer and live referee answer every sentence, exactly as on the server.
// `httpx` is replaced by a stub that refuses to connect; with the model off and confirmations
// rendered only, no code path reaches it. Loaded on first use (Pyodide is about 10 MB).
window.MiraEngine = (function () {
  "use strict";
  const PYODIDE = "https://cdn.jsdelivr.net/pyodide/v0.27.7/full/";
  let ready = null;

  const BOOT = `
import json, os, sys, types, uuid, time
os.environ["CONCIERGE_LLM"] = "off"          # no model in the browser
os.environ["CONFIRMATION_MODE"] = "sim"      # confirmations are rendered, never sent
_httpx = types.ModuleType("httpx")
class HTTPError(Exception): pass
class AsyncClient:
    def __init__(self, *a, **k):
        raise RuntimeError("no network in the browser demo")
_httpx.HTTPError, _httpx.AsyncClient = HTTPError, AsyncClient
sys.modules["httpx"] = _httpx
sys.path.insert(0, "/engine")
from datetime import date
from concierge.telemetry import Hub
from concierge.agent import CallAgent
from concierge import replay
import js

class BrowserHub(Hub):
    """Hub that also hands every event to the dashboard on this page."""
    def publish(self, session, event, **data):
        ev = super().publish(session, event, **data)
        js.MiraEngine.emit(json.dumps(ev, default=str))
        return ev

hub = BrowserHub()
agents = {}
TODAY = date.fromisoformat(FROZEN_TODAY)

async def sim(session, text, interrupt=None):
    """Same steps as POST /api/sim in concierge/app.py, with the model off."""
    t_recv = time.perf_counter()
    text = (text or "").strip()[:500]
    if session not in agents:
        session = "sim-" + uuid.uuid4().hex[:8]
        agents[session] = CallAgent(session, hub, None, caller_id=None, channel="simulator", lang="en", today=TODAY)
        r = agents[session].start()
        if not text:
            return json.dumps({"session": session, "reply": r.text, "state": r.state.value, "end": None, "lang": r.lang})
    agent = agents[session]
    if interrupt:
        agent.interrupt(interrupt)
    reply, timing = await agent.handle(text)
    hub.publish(session, "latency", e2e_ms=round((time.perf_counter() - t_recv) * 1000, 1), via="simulator", llm=False)
    return json.dumps({"session": session, "reply": reply.text, "state": reply.state.value, "end": reply.end,
                       "timing": timing, "lang": reply.lang}, default=str)

async def parity_json(recordings_json):
    out = []
    for rec in json.loads(recordings_json):
        out.append(await replay.parity(rec))
    return json.dumps(out, default=str)
`;

  function loadScript(src) {
    return new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = src; s.crossOrigin = "anonymous"; s.onload = resolve;
      s.onerror = () => reject(new Error("could not load " + src));
      document.head.appendChild(s);
    });
  }

  async function boot() {
    await loadScript(PYODIDE + "pyodide.js");
    const py = await window.loadPyodide({ indexURL: PYODIDE });
    const manifest = await (await fetch("data/engine.json")).json();
    for (const rel of manifest.files) {
      const r = await fetch("engine/concierge/" + rel);
      if (!r.ok) throw new Error("missing engine file " + rel);
      const path = "/engine/concierge/" + rel;
      py.FS.mkdirTree(path.slice(0, path.lastIndexOf("/")));
      py.FS.writeFile(path, await r.text());
    }
    py.globals.set("FROZEN_TODAY", manifest.today);
    await py.runPythonAsync(BOOT);
    return py;
  }

  function load() {
    if (!ready) ready = boot().catch((e) => { ready = null; throw e; });
    return ready;
  }

  async function sim(body) {
    const py = await load();
    const out = await py.globals.get("sim")(body.session || "", body.text || "", body.interrupt || null);
    return JSON.parse(out);
  }

  async function parity(recordings) {
    const py = await load();
    return JSON.parse(await py.globals.get("parity_json")(JSON.stringify(recordings)));
  }

  function emit(evJson) { if (window.MiraReplay) window.MiraReplay.push(evJson); }

  return { load, sim, parity, emit };
})();
