// Judge demo: feeds a RECORDED simulator call into the unmodified dashboard (static/dashboard.html).
// The dashboard opens `new EventSource("/api/events")` and calls fetch("/healthz") and
// fetch("/api/sim"); on this static site those are answered here:
//   EventSource -> the recorded telemetry events of data/calls/<r>.json, on the replay clock
//   /healthz    -> "Claude off (rules only)", which is how every recording was made
//   /api/sim    -> the in-browser engine (engine.js: the app's own Python files under Pyodide),
//                  enabled only when data/parity.json proves it reproduces every recording.
// Nothing here talks to Twilio, Anthropic or any server of ours.
(function () {
  "use strict";
  const params = new URLSearchParams(location.search);
  const REC = (params.get("r") || "booking").replace(/[^a-z0-9-]/gi, "");
  const realFetch = window.fetch.bind(window);
  const json = (obj) => new Response(JSON.stringify(obj), { headers: { "content-type": "application/json" } });
  const $ = (s) => document.querySelector(s);
  let speed = Math.max(1, Math.min(4, Number(params.get("speed")) || 1));
  let es = null, rec = null, i = 0, clock = 0, paused = false, timer = null, last = 0;
  let engineOk = false;

  function status(text, cls) { const el = $("#rp-status"); if (el) { el.textContent = text; el.className = "rp-status " + (cls || ""); } }
  function push(ev) { if (es && es.onmessage) es.onmessage({ data: typeof ev === "string" ? ev : JSON.stringify(ev) }); }

  class ReplayEventSource {
    constructor() { this.onmessage = null; this.onopen = null; this.onerror = null; es = this; setTimeout(start, 0); }
    close() {}
  }
  window.EventSource = ReplayEventSource;

  window.fetch = function (input, init) {
    const url = String(input instanceof Request ? input.url : input);
    if (url.startsWith("/healthz")) return Promise.resolve(json({ ok: true, llm: false, model: null }));
    if (url.startsWith("/api/sim")) {
      if (!engineOk) return Promise.resolve(json({ error: "engine disabled" }));
      status("Running your sentence through the Python dialog code in this browser…");
      return window.MiraEngine.sim(JSON.parse((init && init.body) || "{}"))
        .then((r) => { status("Your call: in-browser engine, model off, not a phone call"); return json(r); })
        .catch((e) => { status("In-browser engine failed: " + e.message, "bad"); throw e; });
    }
    return realFetch(input, init);
  };

  function tick() {
    const now = performance.now();
    if (!paused) clock += ((now - last) / 1000) * speed;
    last = now;
    while (rec && i < rec.events.length && rec.events[i].replay_at <= clock) push(rec.events[i++]);
    progress();
    if (rec && i >= rec.events.length) { clearInterval(timer); timer = null; done(); }
  }
  function progress() {
    if (!rec || i >= rec.events.length) return;
    const agent = rec.events.slice(0, i).filter((e) => e.event === "turn" && e.role === "agent").length;
    status(`Replaying “${rec.title}” · agent turn ${agent}/${rec.agentTurns}${paused ? " · paused" : ""}`);
  }
  function done() {
    status(`Replay finished: “${rec.title}”, ${rec.agentTurns} agent turns, recorded ${rec.recorded_date}`);
    const p = $("#rp-play"); if (p) { p.textContent = "Replay again"; p.setAttribute("aria-label", "Replay again"); }
  }

  async function start() {
    const flag = (id, ok, text) => { const e = $(id); if (!e) return; e.className = ok ? "ok" : "bad"; e.lastElementChild.textContent = text; };
    let r;
    try { r = await realFetch(`data/calls/${REC}.json`); if (!r.ok) throw new Error("HTTP " + r.status); rec = await r.json(); }
    catch (e) { status(`No recording named “${REC}”. Open the list of replays.`, "bad"); return; }
    rec.agentTurns = rec.events.filter((e) => e.event === "turn" && e.role === "agent").length;
    document.title = `Replay · ${rec.title} · The Lantern Bay Inn`;
    if (es.onopen) es.onopen();
    flag("#conn", true, "Replay: recorded events");
    const c = $("#rp-controls"); if (c) c.hidden = false;
    const sp = $("#rp-speed"); if (sp) { sp.value = String(speed); sp.onchange = () => { speed = Number(sp.value) || 1; }; }
    $("#rp-play").onclick = () => {
      if (!timer) { location.reload(); return; }
      paused = !paused; $("#rp-play").textContent = paused ? "Play" : "Pause";
      $("#rp-play").setAttribute("aria-label", paused ? "Resume the replay" : "Pause the replay"); progress();
    };
    $("#rp-end").onclick = () => { clock = Infinity; tick(); };
    $("#rp-restart").onclick = () => location.reload();
    last = performance.now();
    timer = setInterval(tick, 50);
    tick();
    setupEngine();
  }

  // ---- "type as the caller": enabled only when parity with the recordings is proven for this build.
  async function setupEngine() {
    const form = $("#sim");
    if (!form) return;
    const note = document.createElement("p");
    note.className = "rp-engine"; note.id = "rp-engine";
    form.insertAdjacentElement("afterend", note);
    const controls = [...form.querySelectorAll("input,button"), ...document.querySelectorAll(".attacks [data-say]")];
    const off = (why) => { engineOk = false; controls.forEach((c) => (c.disabled = true)); note.classList.add("bad"); note.textContent = why; };
    try {
      const [meta, engine, parity] = await Promise.all(["data/meta.json", "data/engine.json", "data/parity.json"]
        .map((u) => realFetch(u).then((x) => { if (!x.ok) throw new Error(u + " missing"); return x.json(); })));
      const sameRecs = JSON.stringify(parity.recordings_sha256) === JSON.stringify(meta.recordings_sha256);
      const sameCode = JSON.stringify(parity.engine_sha256) === JSON.stringify(engine.sha256);
      const allOk = parity.results && parity.results.length && parity.results.every((x) => x.ok);
      if (!(sameRecs && sameCode && allOk)) { off("Typing is off: browser parity with these recordings is not proven for this build."); return; }
      engineOk = true;
      note.textContent = `Typing runs the app's own Python dialog code in your browser (Pyodide, model off, calendar fixed at ${engine.today}). ` +
        `Parity: replaying all ${parity.results.length} recordings in the browser gave identical events (${parity.checked_at.slice(0, 10)}). ` +
        `First sentence loads the engine (about 10 MB).`;
      const input = $("#simtext"); if (input) input.addEventListener("focus", () => window.MiraEngine.load().catch(() => {}), { once: true });
    } catch (e) { off("Typing is off: " + e.message + "."); }
  }

  window.MiraReplay = { push, get recording() { return rec; } };
})();
