// Captures the dashboard while a SIMULATED call runs. Started by record_simulated_call.py.
// It saves timestamped JPEG frames (frame-<epoch ms>.jpg); the Python script turns them into the
// video, so picture and sound share one clock even when the machine is busy.
// usage: NODE_PATH=<dir with playwright> node record_dashboard.cjs <dashboard url> <frames dir>
const path = require("path");
const { chromium } = require("playwright");
const [url, dir, voices] = process.argv.slice(2);
const BANNER = ["SIMULATED CALL", "Scripted local ConversationRelay simulator · " + (voices || "synthetic voices") +
  " · no phone network, no Twilio service · not a real call"];

(async () => {
  const browser = await chromium.launch();
  // 1280x720 layout rendered at 1.5x: the frames are 1920x1080.
  const page = await browser.newPage({ viewport: { width: 1280, height: 720 }, deviceScaleFactor: 1.5 });
  await page.goto(url, { waitUntil: "domcontentloaded" });
  await page.evaluate(() => document.fonts.ready);
  // Lower third: stays on every frame, in the dashboard's own "simulated" colours.
  await page.addStyleTag({ content:
    "#sim-banner{position:fixed;left:0;right:0;bottom:0;z-index:99999;height:42px;display:flex;align-items:center;" +
    "justify-content:center;gap:14px;background:#3d2a06;color:#fbf1d9;font:500 14px/1.2 'Hanken Grotesk',system-ui,sans-serif;" +
    "border-top:2px dashed #e6b965}" +
    "#sim-banner b{font-weight:700;letter-spacing:.06em;background:#e6b965;color:#2a1c02;padding:4px 10px;border-radius:999px}" +
    "html,body{height:100% !important}body{padding-bottom:42px !important}" });
  await page.evaluate(([head, text]) => {
    const b = document.createElement("div"); b.id = "sim-banner";
    const h = document.createElement("b"); h.textContent = head;
    const t = document.createElement("span"); t.textContent = text;
    b.append(h, t); document.body.appendChild(b);
  }, BANNER);
  let stop = false;
  process.stdin.once("data", () => { stop = true; });       // any line on stdin = stop
  console.log(JSON.stringify({ ready: true, t0: Date.now() }));
  let frames = 0;
  while (!stop) {
    const t = Date.now();
    await page.screenshot({ path: path.join(dir, `frame-${t}.jpg`), type: "jpeg", quality: 85 });
    frames += 1;
    await new Promise((r) => setTimeout(r, Math.max(0, 200 - (Date.now() - t))));   // about 5 frames a second
  }
  const badge = await page.textContent("#mode");
  console.log(JSON.stringify({ done: true, frames, tClose: Date.now(), badge }));
  browser.close().catch(() => {});
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
