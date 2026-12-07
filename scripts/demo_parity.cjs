// Browser parity check for the judge demo's "type as the caller" engine.
// Serves demo/site locally, opens it in Chromium (Playwright), loads the app's Python files under
// Pyodide exactly as a visitor's browser does, replays EVERY recording's inputs and compares the
// events with the recorded ones (concierge/replay.py: parity). Writes demo/site/data/parity.json,
// which the page reads: the typing box is enabled only if every recording matched for these
// exact recordings and engine files. Exit code 1 on any mismatch.
// usage: NODE_PATH=<dir with playwright> node scripts/demo_parity.cjs [site dir]
// Needs network access to cdn.jsdelivr.net (Pyodide). No Twilio, no Anthropic, no keys.
const http = require("http");
const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright");

const SITE = path.resolve(process.argv[2] || path.join(__dirname, "..", "demo", "site"));
const TYPES = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".json": "application/json", ".py": "text/plain" };

function serve() {
  const srv = http.createServer((req, res) => {
    const rel = decodeURIComponent(new URL(req.url, "http://x").pathname).replace(/^\/+/, "") || "index.html";
    const file = path.join(SITE, rel);
    if (!file.startsWith(SITE) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) { res.writeHead(404); res.end(); return; }
    res.writeHead(200, { "content-type": TYPES[path.extname(file)] || "application/octet-stream" });
    fs.createReadStream(file).pipe(res);
  });
  return new Promise((r) => srv.listen(0, "127.0.0.1", () => r(srv)));
}

(async () => {
  const srv = await serve();
  const base = `http://127.0.0.1:${srv.address().port}`;
  const browser = await chromium.launch();
  const page = await browser.newPage();
  const errors = [];
  page.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });
  page.on("pageerror", (e) => errors.push(String(e)));
  await page.goto(`${base}/desk.html?r=booking&speed=4`);
  const meta = JSON.parse(fs.readFileSync(path.join(SITE, "data", "meta.json")));
  const engine = JSON.parse(fs.readFileSync(path.join(SITE, "data", "engine.json")));
  const recs = meta.calls.map((c) => JSON.parse(fs.readFileSync(path.join(SITE, "data", "calls", c.id + ".json"))));
  const results = await page.evaluate((r) => window.MiraEngine.parity(r), recs);
  // The typing path (POST /api/sim in the app) answers a first sentence with an engine price.
  const typed = await page.evaluate(async () => {
    const a = await window.MiraEngine.sim({ session: "", text: "" });
    const b = await window.MiraEngine.sim({ session: a.session, text: "Two adults from March 12th to the 15th" });
    return { greeting: a.reply, reply: b.reply, state: b.state };
  });
  await browser.close();
  srv.close();
  const ok = results.every((x) => x.ok) && /\$\d/.test(typed.reply) && typed.state === "QUOTE";
  const out = {
    checked_at: new Date().toISOString(), browser: "chromium (playwright)", pyodide: "0.27.7",
    recordings_sha256: meta.recordings_sha256, engine_sha256: engine.sha256,
    results: results.map(({ mismatches, ...r }) => (r.ok ? r : { ...r, mismatches })),
    typed_check: typed, console_errors: errors,
  };
  fs.writeFileSync(path.join(SITE, "data", "parity.json"), JSON.stringify(out, null, 1));
  for (const r of results) console.log(`${r.ok ? "IDENTICAL " : "MISMATCH  "} ${r.id}: ${r.events} events, ${r.agent_turns} agent turns`);
  console.log(`typed: ${typed.reply}`);
  if (errors.length) console.log("console errors:", errors);
  process.exit(ok ? 0 : 1);
})().catch((e) => { console.error(e); process.exit(1); });
