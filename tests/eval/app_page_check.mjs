// The automatic check of the control app: the miuix app of app/web/miuix/ (built by the miuix
// stage of the Dockerfile, or by web-miuix/build.sh). Node 22 or newer, and Chrome.
// No npm package: it drives Chrome through the DevTools protocol with the WebSocket of Node.
//
//   node tests/eval/app_page_check.mjs                 # starts tests/eval/app_page.py serve itself
//   node tests/eval/app_page_check.mjs --url "<address from app_page.py>"   # a server that runs already
//
// It loads "/" with the synthetic data of tests/eval/app_page.py at the size of a phone with touch input,
// and opens pages of the app from links. A step fails (exit 1) on one of these signals:
//   1. a script of the page throws;  2. it logs an error (console.error);
//   3. a promise rejection that nothing catches;  4. a same-origin answer with a status of 400 or more;
//   5. a request to /api/ with no initData;  6. a refusal or a traceback in the log of the server;
//   7. "/" does not go to /m/, or the app does not start within 60 s;
//   8. after an error event before the start, the notice start_failed is not shown, or the loading screen
//   stays after the app starts;
//   12. a touch drag does not move a long page, or the page has no end after 30 drags;
//   13. the number field does not ask for the number keyboard (inputmode numeric or decimal);
//   14. typed digits and the Done key do not send the value;  15. Telegram's vertical swipes stay on;
//   19. a tap on the (i) button of a row opens no popup, opens the list of the row, or sends a change, or a
//   tap beside the popup does not close it;  20. a tap on a choice row opens no list, or a tap on an entry sends no value;
//   21. the (i) button of the page Models opens no sheet, or a tap over the sheet does not close it;
//   22. the sheet that adds a provider has no preset in its grid, its format list does not open
//   above the sheet, or its connect button sends no POST /api/models/provider/<name> with the chosen format,
//   the base URL of that format and the headers of the preset;
//   23. the page Activity does not ask for /api/turns and /api/chats, a tap on its first row asks for
//   no turn or opens no sheet, or a tap over the sheet does not close it;
//   24. the sheet of a provider of the environment sends no key, or its removal button (with its dialog) sends no DELETE;
//   27. the dialog of the time zone has no field, or its key Done does not send the zone of the device.
// It prints one line for each step and `PAGE CHECK passed` or `PAGE CHECK failed` at the end.
//
// The script of Telegram is not loaded from the network: Chrome gets a small double of
// `Telegram.WebApp` that reads the signed initData of the address (`#tgWebAppData=...`).
// The server refuses each request with no initData; a refusal in its log is a problem.
// Environment: CHROME (default google-chrome), PYTHON (default python3).
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { firstPage, openChrome } from "./chrome.mjs";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const args = process.argv.slice(2);
const option = (name, fallback) => {
  const at = args.indexOf(name);
  return at >= 0 && at + 1 < args.length ? args[at + 1] : fallback;
};
const PORT = Number(option("--port", "18788"));
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

// The double of telegram-web-app.js: the fields and functions that app.js and the tabs use.
const TELEGRAM_DOUBLE = `(function () {
  var hash = new URLSearchParams(window.location.hash.slice(1));
  var raw = hash.get("tgWebAppData") || "";
  var user = {};
  try { user = JSON.parse(new URLSearchParams(raw).get("user") || "{}"); } catch (error) { user = {}; }
  var none = function () {};
  window.namiTelegramCalls = [];
  window.Telegram = { WebApp: {
    initData: raw, initDataUnsafe: { user: user }, colorScheme: "dark",
    ready: none, expand: none, onEvent: none,
    disableVerticalSwipes: function () { window.namiTelegramCalls.push("disableVerticalSwipes"); },
    showConfirm: function (question, done) { done(false); },
    BackButton: { show: none, hide: none, onClick: none, offClick: none }
  } };
}());`;

// Each problem of the page, as one line.
const problems = [];
const steps = [];
// The y of the first row of the page Activity at the size of the phone of the miuix steps (CSS pixels).
const ACTIVITY_FIRST_ROW = 115;
let server = null;
let closeChrome = () => {};

function cleanUp() {
  closeChrome();
  if (server) { server.kill("SIGKILL"); }
}
process.on("exit", cleanUp);

// Start app_page.py serve and give the address that it prints.
async function startServer() {
  const python = process.env.PYTHON || "python3";
  server = spawn(python, [join(ROOT, "tests", "eval", "app_page.py"), "serve", "--port", String(PORT),
    "--public-port", String(PORT), "--seconds", "300"], { cwd: ROOT, stdio: ["ignore", "pipe", "pipe"] });
  let out = "";
  server.stdout.on("data", (chunk) => { out += chunk.toString(); });
  // The log of the server: a refused request of the page is a problem.
  server.stderr.on("data", (chunk) => {
    for (const line of chunk.toString().split("\n")) {
      if (!line.trim()) { continue; }
      console.log(`server: ${line}`);
      if (line.includes("request refused") || line.includes("Traceback")) { problems.push(`server: ${line.trim()}`); }
    }
  });
  for (let i = 0; i < 300; i++) {
    const line = out.split("\n").find((one) => one.startsWith("http://"));
    if (line) { return line.trim(); }
    if (server.exitCode !== null) { throw new Error(`app_page.py stopped with exit code ${server.exitCode}`); }
    await sleep(100);
  }
  throw new Error("app_page.py printed no address in 30 s");
}

async function startChrome() {
  // The app draws with WebGL2. A machine for checks has no GPU, and Chrome 159 uses the software WebGL only with
  // --enable-unsafe-swiftshader (openChrome gives it). Without it the page has no canvas, and no tap has an effect.
  const browser = openChrome(["--disable-gpu", "--no-first-run", "--no-default-browser-check",
    "--remote-debugging-port=0", "--window-size=412,915"]);
  closeChrome = browser.close;
  return firstPage(browser);
}

async function main() {
  const url = option("--url", "") || await startServer();
  const base = new URL(url);
  const ws = new WebSocket(await startChrome());
  await new Promise((done, fail) => { ws.addEventListener("open", done); ws.addEventListener("error", fail); });

  let id = 0;
  const waiting = new Map();
  const open = new Map();
  // Each POST to /api/ with its body, and each DELETE (the steps look for the value that a field sent).
  const posts = [];
  // The path and the query of each GET to /api/ (the step of the page Activity looks for its requests).
  const gets = [];
  let lastNetwork = Date.now();
  const send = (method, params = {}) => new Promise((done, fail) => {
    const n = ++id;
    waiting.set(n, (answer) => (answer.error ? fail(new Error(`${method}: ${answer.error.message}`)) : done(answer.result)));
    ws.send(JSON.stringify({ id: n, method, params }));
  });
  const where = () => steps[steps.length - 1] || "start";

  ws.addEventListener("message", (event) => {
    const m = JSON.parse(event.data);
    if (m.id && waiting.has(m.id)) { waiting.get(m.id)(m); waiting.delete(m.id); return; }
    const p = m.params || {};
    if (m.method === "Page.frameNavigated" && p.frame && !p.frame.parentId) {
      // A new document: a request of the old document gets no end event (Chrome stops the fonts of the
      // app at a navigation), so it does not hold the steps of the new document.
      open.clear();
    } else if (m.method === "Runtime.exceptionThrown") {
      const d = p.exceptionDetails || {};
      const text = (d.exception && d.exception.description) || d.text || "exception";
      problems.push(`${where()}: script error: ${text.slice(0, 1500)} (${d.url || ""}:${(d.lineNumber ?? -1) + 1})`);
    } else if (m.method === "Runtime.consoleAPICalled" && (p.type === "error" || p.type === "assert")) {
      const text = (p.args || []).map((arg) => arg.value ?? arg.description ?? "").join(" ");
      // The Kotlin/Wasm runtime of the miuix app writes this note as an error on each load; it is no fault.
      if (text.startsWith("Accessing `memory` via `wasmExports` is deprecated")) { return; }
      problems.push(`${where()}: console error: ${text.slice(0, 300)}`);
    } else if (m.method === "Fetch.requestPaused") {
      // The favicon of Chrome gets an empty answer: the server refuses a path with no initData.
      const favicon = new URL(p.request.url).pathname === "/favicon.ico";
      send("Fetch.fulfillRequest", favicon ? { requestId: p.requestId, responseCode: 204 } : { requestId: p.requestId,
        responseCode: 200, responseHeaders: [{ name: "Content-Type", value: "text/javascript" }],
        body: Buffer.from(TELEGRAM_DOUBLE).toString("base64") }).catch((error) => problems.push(`fetch double: ${error.message}`));
    } else if (m.method === "Network.requestWillBeSent") {
      const path = new URL(p.request.url).pathname;
      const auth = (p.request.headers || {}).Authorization || "";
      if (path.startsWith("/api/") && auth.length <= "tma ".length) {
        problems.push(`${where()}: ${p.request.method} ${path} has no initData`);
      }
      if (p.request.method === "POST" && path.startsWith("/api/")) { posts.push(`${path} ${p.request.postData || ""}`); }
      if (p.request.method === "DELETE" && path.startsWith("/api/")) { posts.push(`DELETE ${path}`); }
      if (p.request.method === "GET" && path.startsWith("/api/")) { gets.push(path + new URL(p.request.url).search); }
      open.set(p.requestId, p.request.url.slice(0, 120));
      lastNetwork = Date.now();
    } else if (m.method === "Network.responseReceived") {
      const status = p.response.status;
      const path = new URL(p.response.url).pathname;
      if (status >= 400 && new URL(p.response.url).origin === base.origin) {
        problems.push(`${where()}: ${status} for ${path}`);
      }
    } else if (m.method === "Network.loadingFinished" || m.method === "Network.loadingFailed") {
      // A request that the check blocks on purpose (the step "start failure") is no problem.
      if (m.method === "Network.loadingFailed" && !p.canceled && p.blockedReason === undefined) {
        problems.push(`${where()}: request failed: ${p.errorText}`);
      }
      open.delete(p.requestId);
      lastNetwork = Date.now();
    }
  });

  await send("Runtime.enable");
  await send("Page.enable");
  await send("Network.enable");
  await send("Fetch.enable", { patterns: [{ urlPattern: "https://telegram.org/*" }, { urlPattern: "*/favicon.ico" }] });
  // A promise rejection that nothing catches becomes a console error (Chrome gives no protocol event for it).
  await send("Page.addScriptToEvaluateOnNewDocument", { source:
    "window.addEventListener('unhandledrejection', function (e) { var r = e.reason; console.error('unhandled rejection: ' + String(r && (r.stack || r.message) || r).slice(0, 300)); });" });

  const evaluate = async (expression) => {
    const got = await send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true });
    if (got.exceptionDetails) { throw new Error(`evaluate: ${got.exceptionDetails.text}`); }
    return got.result.value;
  };
  // Wait until no request is open for 400 ms (at most 10 s).
  const settle = async () => {
    // The event of a request that a click started can arrive after the answer of the click.
    await sleep(300);
    const end = Date.now() + 10000;
    while (Date.now() < end) {
      if (open.size === 0 && Date.now() - lastNetwork > 400) { return; }
      await sleep(50);
    }
    problems.push(`${where()}: requests still open after 10 s: ${open.size} ${JSON.stringify([...open.values()])}`);
  };
  // The address of the Mini App ("/") must go to the app (/m/) with its query, and the app must start.
  steps.push("load");
  const first = new URL(url);
  first.search = "?tab=settings";
  await send("Page.navigate", { url: first.toString() });
  const loaded = "document.readyState === 'complete' && location.pathname === '/m/' && document.getElementById('wait') === null";
  const end = Date.now() + 60000;
  while (Date.now() < end && !(await evaluate(loaded).catch(() => false))) { await sleep(200); }
  const at = await evaluate("location.pathname + location.search + ' ' + ((document.getElementById('wait-percent') || {}).textContent || '')");
  if (!(await evaluate(loaded).catch(() => false))) { problems.push(`load: the app did not start (${at})`); }
  console.log(`step load: ${at}`);
  if (!(await evaluate("Boolean(document.createElement('canvas').getContext('webgl2'))"))) {
    throw new Error("this Chrome has no WebGL2, so the app cannot draw; the steps say nothing about the app");
  }
  // 8. A script error before the start (here a synthetic `error` event) shows the notice `start_failed`;
  // the app that starts later still removes the loading screen.
  steps.push("start failure");
  // The script of the app is blocked, so the app cannot start before the notice: an `error` event at
  // DOMContentLoaded must show it. Then the script is added again: the late start must remove the screen.
  const early = await send("Page.addScriptToEvaluateOnNewDocument", { source:
    "document.addEventListener('DOMContentLoaded', function () { window.dispatchEvent(new ErrorEvent('error', " +
    "{ error: new WebAssembly.CompileError('invalid value type') })); });" });
  await send("Network.setBlockedURLs", { urls: ["*/m/nami.js*"] });
  const failing = new URL(url);
  failing.pathname = "/m/";
  failing.search = "?tab=status";
  await send("Page.navigate", { url: failing.toString() });
  const noteShown = "(function () { var n = document.getElementById('wait-note'); return Boolean(n && !n.hidden && n.textContent); }())";
  let shown = false;
  for (let i = 0; i < 100 && !shown; i++) { await sleep(100); shown = await evaluate(noteShown).catch(() => false); }
  await send("Network.setBlockedURLs", { urls: [] });
  await send("Page.removeScriptToEvaluateOnNewDocument", { identifier: early.identifier });
  await evaluate(`(function () {
    var old = Array.prototype.filter.call(document.scripts, function (s) { return /nami\.js/.test(s.src); })[0];
    var again = document.createElement("script");
    again.src = old ? old.src : "nami.js";
    document.body.appendChild(again);
    return true;
  }())`);
  const gone = "document.getElementById('wait') === null";
  const until = Date.now() + 60000;
  while (Date.now() < until && !(await evaluate(gone).catch(() => false))) { await sleep(200); }
  const removed = await evaluate(gone).catch(() => false);
  if (!shown) { problems.push("start failure: the notice start_failed is not shown"); }
  // The log of the server gets the class of the error, as one word of UI_SEEN.
  const told = await evaluate("performance.getEntriesByType('resource').map((e) => e.name.split('seen=')[1]).filter(Boolean)[0] || ''");
  if (told !== "old_browser") { problems.push(`start failure: the server was told ${JSON.stringify(told)}, not old_browser`); }
  const causes = await evaluate(`[new WebAssembly.LinkError("import object field"), new RangeError("could not allocate memory"),
    new TypeError("Failed to fetch dynamically imported module"), new TypeError("Load failed"), new Error("Failed to create WebGL context"),
    new Error("x"), "text", null, undefined].map((e) => window.namiStartCause(e, "rejection")).join(" ")`);
  if (causes !== "old_browser memory download download graphics rejection rejection rejection rejection") {
    problems.push(`start failure: the classes of the errors are ${causes}`);
  }
  if (!removed) { problems.push("start failure: the app started late and the loading screen stays"); }
  console.log(`step start failure: notice=${shown} told=${told} removed=${removed}`);
  await miuix({ url, send, evaluate, settle, posts, gets });
  ws.close();
}

// The miuix app: a canvas, so the steps read pictures of the screen, the hidden text field of
// Compose (in a shadow root) and the requests. A phone of 400 x 860 CSS pixels with touch input.
async function miuix({ url, send, evaluate, settle, posts, gets }) {
  const width = 400;
  const height = 860;
  await send("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: 2, mobile: true });
  await send("Emulation.setTouchEmulationEnabled", { enabled: true, maxTouchPoints: 5 });
  const picture = async () => {
    const shot = await send("Page.captureScreenshot", { format: "png" });
    return createHash("sha1").update(shot.data).digest("hex");
  };
  const touch = async (points) => {
    await send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [points[0]] });
    for (const point of points.slice(1)) {
      await send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [point] });
      await sleep(16);
    }
    await send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
  };
  // The picture when the page is at rest: a page springs back after a drag past its end, so two
  // pictures 400 ms apart must be equal. After 8 seconds it gives the last picture.
  const still = async () => {
    await sleep(500);
    let last = await picture();
    for (let i = 0; i < 20; i++) {
      await sleep(400);
      const now = await picture();
      if (now === last) { return now; }
      last = now;
    }
    return last;
  };
  // A finger that moves 300 pixels up in 12 steps, at the right side (no row is pressed there).
  const dragUp = () => touch(Array.from({ length: 13 }, (_, i) => ({ x: width - 20, y: 600 - i * 25 })));
  const focused = () => evaluate(`(function () {
    var host = document.activeElement;
    var inner = host && host.shadowRoot ? host.shadowRoot.activeElement : null;
    // Compose focuses its canvas on a tap; a text field focuses a hidden element that takes the text
    // (a textarea or an input before Compose Multiplatform 1.13, an editable span from 1.13).
    return inner && (inner.tagName === "TEXTAREA" || inner.tagName === "INPUT" || inner.isContentEditable) ? inner.tagName + ":" + inner.inputMode : "";
  }())`);
  const open = async (name, query) => {
    steps.push(name);
    const next = new URL(url);
    next.pathname = "/m/";
    next.search = `${query}&step=${steps.length}`;
    await send("Page.navigate", { url: next.toString() });
    // namiStarted() removes #wait; when the app does not start, #wait stays and shows why.
    const ready = "document.readyState === 'complete' && document.getElementById('wait') === null";
    const end = Date.now() + 60000;
    while (Date.now() < end && !(await evaluate(ready).catch(() => false))) { await sleep(200); }
    // The fonts and the first answer of the API.
    await sleep(3000);
    await settle();
    if (!(await evaluate(ready).catch(() => false))) {
      const path = await evaluate("location.pathname + location.search");
      problems.push(`${name}: the app did not start (${path})`);
      return false;
    }
    return true;
  };
  // 12. Pages that are longer than the screen with the synthetic data: each must move under a finger.
  // The page Models is one of them: it opens from a link and has the uses and the providers.
  for (const [name, query] of [["miuix settings", "?tab=settings"], ["miuix group", "?group=conversation"], ["miuix models", "?page=models"]]) {
    if (!(await open(name, query))) { continue; }
    let last = await still();
    let drags = 0;
    let moved = 0;
    for (drags = 1; drags <= 30; drags++) {
      await dragUp();
      const now = await still();
      if (now === last) { break; }
      moved += 1;
      last = now;
    }
    if (moved === 0) { problems.push(`${name}: a touch drag does not scroll the page`); }
    else if (drags > 30) { problems.push(`${name}: the page has no end after 30 touch drags`); }
    console.log(`step ${name}: touch drags that moved the page=${moved}`);
  }
  // 19 to 21. The glass layers. The first row of the group "conversation" is a choice (PERSONA_TONE)
  // with a note: its (i) button is beside its name, its value at the right. A row is 56 pixels high, and
  // the title of the first part is above it.
  if (await open("miuix note", "?group=conversation")) {
    const rest = await still();
    const before = posts.length;
    await touch([{ x: 82, y: 168 }]);
    const shown = await still();
    if (shown === rest) { problems.push("miuix note: a tap on the (i) button opens no popup"); }
    if (posts.length !== before) { problems.push(`miuix note: a tap on the (i) button sent ${JSON.stringify(posts[posts.length - 1])}`); }
    await touch([{ x: 200, y: 700 }]);
    if ((await still()) !== rest) { problems.push("miuix note: a tap beside the popup does not close it"); }
    console.log(`step miuix note: popup=${shown !== rest}`);
    // The list of the choice: its second entry is 64 pixels under the row.
    await touch([{ x: 350, y: 168 }]);
    const list = await still();
    if (list === rest) { problems.push("miuix choice: a tap on the row opens no list"); }
    // Before 2026-12-02 the whole row opened its list: then the (i) tap and the row tap show the same picture.
    if (list === shown) { problems.push("miuix note: the (i) button opens the list of the row, not its note"); }
    await touch([{ x: 217, y: 232 }]);
    await sleep(1500);
    await settle();
    const sent = posts.slice(before).find((one) => one.startsWith("/api/settings/PERSONA_TONE "));
    if (!sent || !sent.includes('"value"')) { problems.push(`miuix choice: a tap on an entry sent ${JSON.stringify(sent || "nothing")}`); }
    console.log(`step miuix choice: list=${list !== rest} sent=${JSON.stringify(sent || "")}`);
  }
  if (await open("miuix sheet", "?page=models")) {
    const rest = await still();
    await touch([{ x: 366, y: 26 }]);
    const shown = await still();
    if (shown === rest) { problems.push("miuix sheet: the (i) button of the top bar opens no sheet"); }
    await touch([{ x: 200, y: 200 }]);
    if ((await still()) !== rest) { problems.push("miuix sheet: a tap over the sheet does not close it"); }
    console.log(`step miuix sheet: sheet=${shown !== rest}`);
  }
  // 23. The page Activity, opened by its link: it asks for the turns and the names of the chats. A tap on
  // the first row asks for the steps of that turn (GET /api/turns/<ID>) and opens a sheet; a tap over the sheet
  // closes it.
  const mark = gets.length;
  if (await open("miuix activity", "?page=activity")) {
    const asked = gets.slice(mark);
    if (!asked.includes("/api/turns") || !asked.includes("/api/chats")) {
      problems.push(`miuix activity: the page asked for ${JSON.stringify(asked)}, not /api/turns and /api/chats`);
    }
    const rest = await still();
    const before = gets.length;
    await touch([{ x: 200, y: ACTIVITY_FIRST_ROW }]);
    const shown = await still();
    const one = gets.slice(before).find((path) => /^\/api\/turns\/[0-9a-f]{8}(-[0-9]+)?$/.test(path));
    if (!one) { problems.push("miuix activity: a tap on the first row asks for no turn"); }
    if (shown === rest) { problems.push("miuix activity: a tap on the first row opens no sheet"); }
    await touch([{ x: 200, y: 120 }]);
    if ((await still()) !== rest) { problems.push("miuix activity: a tap over the sheet does not close it"); }
    console.log(`step miuix activity: asked=${JSON.stringify(asked)} turn=${one || ""} sheet=${shown !== rest}`);
  }
  // 25. The memories of a chat, opened by their link. A typed word asks the server for the memories with it; the
  // sign of the first row asks a question, and only its button deletes that memory.
  if (await open("miuix memories", "?chat=-100123/memories")) {
    const before = posts.length;
    await still();
    await touch([{ x: 200, y: 125 }]);
    await send("Input.insertText", { text: "Kai" });
    await sleep(1000);
    await settle();
    const search = gets.find((path) => path.startsWith("/api/chats/-100123/memories?") && /[?&]q=(Kai|%4b%61%69)$/i.test(path));
    if (!search) { problems.push("miuix memories: a typed word asks for no memories"); }
    await still();
    await touch([{ x: 352, y: 200 }]);
    await still();
    if (posts.length !== before) { problems.push("miuix memories: the sign of a row deletes with no question"); }
    await touch([{ x: 284, y: 799 }]);
    await sleep(1000);
    await settle();
    const deleted = posts.slice(before);
    // The first row of the search is the second synthetic memory.
    if (deleted.length !== 1 || deleted[0] !== "DELETE /api/chats/-100123/memories/2") {
      problems.push(`miuix memories: the button of the question sent ${JSON.stringify(deleted)}`);
    }
    console.log(`step miuix memories: search=${Boolean(search)} sent=${JSON.stringify(deleted)}`);
  }
  // Her impressions of the members: the second row of the last card of the page of a chat opens them.
  if (await open("miuix impressions", "?chat=-100123")) {
    for (let n = 0; n < 3; n++) { await dragUp(); }
    const rest = await still();
    const impressionMark = gets.length;
    await touch([{ x: 200, y: 719 }]);
    const shown = await still();
    const asked = gets.slice(impressionMark).includes("/api/chats/-100123/impressions");
    if (!asked) { problems.push("miuix impressions: a tap on the row asks for no impressions"); }
    if (shown === rest) { problems.push("miuix impressions: a tap on the row opens no page"); }
    console.log(`step miuix impressions: asked=${asked} shown=${shown !== rest}`);
  }
  // 26. Her room, opened by its link: it asks for the room, and the page with the picture moves under a finger.
  const roomMark = gets.length;
  if (await open("miuix room", "?page=room")) {
    const asked = gets.slice(roomMark).includes("/api/room");
    if (!asked) { problems.push("miuix room: the page asks for no room"); }
    const rest = await still();
    await dragUp();
    if ((await still()) === rest) { problems.push("miuix room: the page has no list of her things under the picture"); }
    console.log(`step miuix room: asked=${asked}`);
  }
  // 22. The sheet that adds a provider, opened by its link. Step one is a grid of the presets of the
  // server in their order, 2 in a row (OpenCode Go: the second of the second row). Step two has the key, the
  // name and the connect button, then the row "Advanced". The format row under it opens its list in a window
  // above the sheet; the second entry of OpenCode Go is Anthropic-compatible, and the base URL follows it.
  if (await open("miuix provider", "?page=models&provider=new")) {
    const before = posts.length;
    await still();
    await touch([{ x: 296, y: 494 }]);
    await still();
    await touch([{ x: 200, y: 808 }]);
    await still();
    await touch([{ x: 200, y: 613 }]);
    await still();
    await touch([{ x: 250, y: 706 }]);
    await still();
    await touch([{ x: 200, y: 493 }]);
    await sleep(1500);
    await settle();
    const sent = posts.slice(before).find((one) => one.startsWith("/api/models/provider/"));
    const want = ['/api/models/provider/opencode-go ', '"format":"anthropic-messages"', '"base_url":"https://opencode.ai/inference/go/anthropic"',
      '"headers":{"x-opencode-session":"{session}"}'];
    if (!sent || want.some((part) => !sent.includes(part)) || sent.includes('"key"')) {
      problems.push(`miuix provider: the preset, the format and the connect button sent ${JSON.stringify(sent || "nothing")}`);
    }
    console.log(`step miuix provider: sent=${JSON.stringify(sent || "")}`);
  }
  // 24. The sheet of a provider that the control app did not add: only its key. A typed key and the connect button
  // send POST /api/models/key/<name>; then the sheet has a button that removes the key, and its dialog asks first.
  if (await open("miuix key", "?page=models&provider=fallback")) {
    const before = posts.length;
    await still();
    await touch([{ x: 200, y: 742 }]);
    await sleep(500);
    await send("Input.insertText", { text: "synthetic-key-0001" });
    await sleep(500);
    await touch([{ x: 200, y: 812 }]);
    await sleep(1500);
    await settle();
    await still();
    await touch([{ x: 200, y: 800 }]);
    await still();
    await touch([{ x: 285, y: 800 }]);
    await sleep(1500);
    await settle();
    const sent = posts.slice(before).filter((one) => one.includes("/api/models/key/"));
    if (sent[0] !== '/api/models/key/fallback {"key":"synthetic-key-0001"}' || sent[1] !== "DELETE /api/models/key/fallback" || sent.length !== 2) {
      problems.push(`miuix key: a typed key, the connect button and the removal sent ${JSON.stringify(sent)}`);
    }
    console.log(`step miuix key: sent=${JSON.stringify(sent)}`);
  }
  // 27. The time zone, the first row of the part "Her days" of the group "abilities": its dialog has a field with the zone of
  // the device, and a typed zone goes to the server.
  if (await open("miuix time zone", "?group=abilities")) {
    let field = "";
    const zone = await evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone");
    await touch([{ x: 240, y: 653 }]);
    for (let i = 0; i < 20 && !field; i++) {
      await sleep(300);
      field = await focused();
    }
    if (!field) { problems.push("miuix time zone: no text field takes the focus"); }
    const save = async () => {
      const before = posts.length;
      await send("Input.dispatchKeyEvent", { type: "keyDown", key: "Enter", text: "\r", windowsVirtualKeyCode: 13 });
      await send("Input.dispatchKeyEvent", { type: "keyUp", key: "Enter", windowsVirtualKeyCode: 13 });
      await sleep(1500);
      await settle();
      return posts.slice(before);
    };
    const own = await save();
    if (own[0] !== `/api/settings/TZ_NAME {"value":"${zone}"}`) { problems.push(`miuix time zone: the zone of the device was not sent: ${JSON.stringify(own)}`); }
    console.log(`step miuix time zone: sent=${JSON.stringify(own)}`);
  }
  // 13 and 14. A number of the group "conversation" (LLM_MAX_TOKENS, a whole number): the last row of the
  // second part (each row is one line of 56 pixels). A tap on the row opens the dialog of the number, with
  // the cursor in its field.
  if (await open("miuix number", "?group=conversation")) {
    let field = "";
    await touch([{ x: 100, y: 551 }]);
    for (let i = 0; i < 20 && !field; i++) {
      await sleep(300);
      field = await focused();
    }
    if (!field) {
      problems.push("miuix number: no text field takes the focus");
    } else {
      // Only numeric and decimal are values of HTML that give the number keyboard ("number" is not one).
      if (!/:(numeric|decimal)$/.test(field)) { problems.push(`miuix number: the field asks for the keyboard ${JSON.stringify(field)}, not numeric or decimal`); }
      const key = async (name, text) => {
        const code = name === "Backspace" ? 8 : name === "Enter" ? 13 : name.toUpperCase().charCodeAt(0);
        await send("Input.dispatchKeyEvent", { type: "keyDown", key: name, text, windowsVirtualKeyCode: code });
        await send("Input.dispatchKeyEvent", { type: "keyUp", key: name, windowsVirtualKeyCode: code });
      };
      for (let i = 0; i < 8; i++) { await key("Backspace"); }
      // A letter is not taken; the digits are. Done (Enter) sends the value.
      for (const ch of "x2048") { await key(ch, ch); }
      await key("Enter", "\r");
      await sleep(1500);
      await settle();
      const sent = posts.find((one) => one.startsWith("/api/settings/LLM_MAX_TOKENS "));
      if (!sent || !sent.endsWith('{"value":2048}')) { problems.push(`miuix number: typed digits and Done sent ${JSON.stringify(sent || "nothing")}`); }
      console.log(`step miuix number: field=${field} sent=${JSON.stringify(sent || "")}`);
    }
    // 15. The page never scrolls, so Telegram must not take a vertical swipe.
    const calls = await evaluate("window.namiTelegramCalls || []");
    if (!calls.includes("disableVerticalSwipes")) { problems.push("miuix: Telegram's vertical swipes stay on"); }
  }
}

try {
  await main();
} catch (error) {
  problems.push(`check: ${error.message}`);
} finally {
  cleanUp();
}
for (const line of problems) { console.log(`problem: ${line}`); }
const failed = problems.length > 0;
console.log(failed ? `PAGE CHECK failed: ${problems.length} problems` : `PAGE CHECK passed: ${steps.length} steps`);
process.exit(failed ? 1 : 0);
