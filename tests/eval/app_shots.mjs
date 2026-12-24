// Pictures of the control app at the size of a phone, with scrolls. Node 22 or newer, and google-chrome.
// Start the page first (tests/eval/app_page.py serve; it stops after 600 s), then:
//   node tests/eval/app_shots.mjs "<address from app_page.py, with ?tab=settings before the #>" /tmp/settings 400 5000
// It writes /tmp/settings-0.png after the load, then one picture after each wheel step (pixels down). It prints the
// path of the page at the end and each start error of the page.
import { spawn } from "node:child_process";
import { writeFileSync } from "node:fs";

const [url, out, ...steps] = process.argv.slice(2);
if (!url || !out) {
  console.error("usage: node app_shots.mjs <address> <out prefix> [wheel pixels ...]");
  process.exit(2);
}
const port = 9333;
const chrome = spawn("google-chrome", ["--headless=new", "--no-sandbox", "--enable-unsafe-swiftshader", `--remote-debugging-port=${port}`, "--hide-scrollbars", "about:blank"], { stdio: "ignore" });
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
try {
  let target;
  for (let i = 0; i < 50 && !target; i++) {
    await sleep(200);
    try { target = (await (await fetch(`http://127.0.0.1:${port}/json`)).json()).find((t) => t.type === "page"); } catch { /* not up yet */ }
  }
  if (!target) throw new Error("chrome did not start");
  const ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((done) => ws.addEventListener("open", done));
  let id = 0;
  const waiting = new Map();
  ws.addEventListener("message", (event) => {
    const m = JSON.parse(event.data);
    if (m.id && waiting.has(m.id)) { waiting.get(m.id)(m); waiting.delete(m.id); }
    if (m.method === "Runtime.consoleAPICalled" && m.params.type === "error") console.log("page error:", JSON.stringify(m.params.args).slice(0, 300));
  });
  const send = (method, params = {}) => new Promise((done) => { const n = ++id; waiting.set(n, done); ws.send(JSON.stringify({ id: n, method, params })); });
  // A phone of 393 x 852 CSS pixels at 2.75.
  await send("Emulation.setDeviceMetricsOverride", { width: 393, height: 852, deviceScaleFactor: 2.75, mobile: true });
  await send("Page.enable");
  await send("Runtime.enable");
  // The reason of a start failure of the app (a promise rejection that nothing catches).
  await send("Page.addScriptToEvaluateOnNewDocument", { source: "window.addEventListener('unhandledrejection', function (e) { var r = e.reason; console.error('start: ' + String(r && (r.message || r)).slice(0, 300)); }, true);" });
  await send("Page.navigate", { url });
  // The first requests of the app can go out before Telegram's script has the initData in this harness: load again.
  await sleep(8000);
  await send("Page.reload", {});
  await sleep(15000);
  const shot = async (name) => {
    const r = await send("Page.captureScreenshot", { format: "png" });
    writeFileSync(`${out}-${name}.png`, Buffer.from(r.result.data, "base64"));
  };
  await shot("0");
  let n = 0;
  for (const dy of steps) {
    n += 1;
    // The wheel at the right edge, so that no row is under the mouse (a row under it is drawn as pressed).
    await send("Input.dispatchMouseEvent", { type: "mouseWheel", x: 390, y: 500, deltaX: 0, deltaY: Number(dy) });
    await sleep(1500);
    await shot(String(n));
  }
  const where = await send("Runtime.evaluate", { expression: "location.pathname + location.search" });
  console.log("page:", where.result.result.value);
  ws.close();
} finally {
  chrome.kill();
}
