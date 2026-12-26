// The bridge between the miuix app (Kotlin/Wasm) and the page: the requests to the API with the
// initData of Telegram (the header that app/control_api.py reads), and the parts of Telegram.WebApp
// that the app uses. Inline scripts are not allowed by the CSP, so this is a file of its own.
(function () {
  "use strict";

  function tg() { return window.Telegram && window.Telegram.WebApp; }

  // The start check: when the Kotlin app has not called namiStarted() within START_MS, or a script
  // error comes before it, the loading screen shows why the app did not start (the notice
  // `start_failed` of /texts.json, in the language of the Telegram user) in #wait-note, an element
  // that loading.js does not write. A later start still removes the screen. The first open downloads
  // about 19 MB.
  var START_MS = 60000;
  var started = false;
  var failed = false;

  function language() {
    var app = tg();
    var code = String((app && app.initDataUnsafe && app.initDataUnsafe.user && app.initDataUnsafe.user.language_code) || "").toLowerCase();
    if (code.indexOf("zh") === 0) { return /tw|hk|mo|hant/.test(code) ? "zh-tw" : "zh"; }
    return code.indexOf("ja") === 0 ? "ja" : "en";
  }

  // The notices of the app in each language: they are here before a request fails.
  // A failed load starts again when a page asks for a notice, so the next failure has its words.
  var notices = null;
  var asking = false;
  function loadNotices() {
    if (notices || asking) { return; }
    asking = true;
    fetch("/texts.json", { cache: "no-store" }).then(function (response) { return response.json(); }).then(function (got) {
      if (got && got.en) { notices = got; }
    }).catch(function () { return null; }).then(function () { asking = false; });
  }
  loadNotices();
  window.namiNotice = function (name, chosen) {
    if (!notices) { loadNotices(); return ""; }
    var mine = notices[chosen] || notices[language()] || notices.en || {};
    return String(mine[name] || "");
  };

  // The class of a start error, as one fixed word (`UI_SEEN` of app/control_api.py): the text of the error stays here.
  // An old WebView cannot compile the app: it needs WebAssembly with garbage collection.
  window.namiStartCause = function (error, other) {
    var text = String((error && error.name) || "") + " " + String((error && error.message) || error || "");
    if (/CompileError|LinkError|SyntaxError/.test(text)) { return "old_browser"; }
    if (/memory/i.test(text)) { return "memory"; }
    if (/fetch|network|load failed|import/i.test(text)) { return "download"; }
    if (/webgl|skia|surface|gpu/i.test(text)) { return "graphics"; }
    return other;
  };

  function back(why) {
    if (started || failed) { return; }
    failed = true;
    // One fixed word to the log of the server (no data): why the app did not start.
    fetch("/ui.json?seen=" + why, { cache: "no-store" }).catch(function () { return null; });
    fetch("/texts.json", { cache: "no-store" }).then(function (response) { return response.json(); }).then(function (got) {
      var mine = (got && (got[language()] || got.en)) || {};
      var wait = document.getElementById("wait");
      var note = document.getElementById("wait-note");
      if (started || !wait || !note || !mine.start_failed) { return; }
      note.textContent = mine.start_failed;
      note.hidden = false;
      wait.classList.add("failed");
    }).catch(function () { return null; });
  }
  var timer = window.setTimeout(function () { back("start_timeout"); }, START_MS);
  window.addEventListener("error", function (event) { back(window.namiStartCause(event.error || event.message, "script_error")); });
  window.addEventListener("unhandledrejection", function (event) { back(window.namiStartCause(event.reason, "rejection")); });
  window.namiStarted = function () {
    if (started) { return; }
    started = true;
    window.clearTimeout(timer);
    fetch("/ui.json?seen=started", { cache: "no-store" }).catch(function () { return null; });
    // The loading screen (loading.js) fades and goes; with no loading.js the element goes at once.
    var wait = document.getElementById("wait");
    if (window.namiLoading) { window.namiLoading.finish(); } else if (wait) { wait.remove(); }
  };

  // One request. The answer is a JSON text {"status": <HTTP status, 0 when no answer>, "body": <text>}.
  window.namiCall = function (method, path, body) {
    var app = tg();
    var init = app && app.initData ? app.initData : "";
    var options = { method: method, headers: { Authorization: "tma " + init }, cache: "no-store" };
    if (body) {
      options.headers["Content-Type"] = "application/json";
      options.body = body;
    }
    return fetch(path, options).then(function (response) {
      return response.text().then(function (text) { return JSON.stringify({ status: response.status, body: text }); });
    }).catch(function () { return JSON.stringify({ status: 0, body: "" }); });
  };

  window.namiDark = function () {
    var app = tg();
    if (app && app.colorScheme) { return app.colorScheme === "dark"; }
    return Boolean(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  };

  window.namiReady = function () {
    var app = tg();
    if (app) {
      app.ready();
      app.expand();
      // The page never scrolls (the canvas scrolls inside it), so Telegram sees a page at its top and
      // takes each downward swipe to make the app smaller or to close it. Bot API 7.7 and newer.
      if (typeof app.disableVerticalSwipes === "function") { app.disableVerticalSwipes(); }
    }
  };

  // The back button of Telegram: shown on a page inside a tab; `onBack` is called on a tap.
  window.namiBack = function (shown, onBack) {
    var app = tg();
    if (!app || !app.BackButton || !app.initData) { return false; }
    if (window.namiBackHandler) { app.BackButton.offClick(window.namiBackHandler); }
    window.namiBackHandler = onBack;
    app.BackButton.onClick(onBack);
    if (shown) { app.BackButton.show(); } else { app.BackButton.hide(); }
    return true;
  };

  // A value of the query of the address (?tab=chats, ?chat=-100123, ?group=models), or "".
  window.namiQuery = function (name) {
    return new URLSearchParams(window.location.search).get(name) || "";
  };

  // The blur of the glass layers. `?blur=0` or `?blur=1` in the address decides (for a test). Else the
  // blur is off when the device asks for less transparency, and for BLUR_REST_MS after a frame check on this
  // device found the blur too slow.
  var BLUR_KEY = "namiBlurSlow";
  var BLUR_REST_MS = 7 * 24 * 3600 * 1000;
  function blurAsked() {
    var value = new URLSearchParams(window.location.search).get("blur");
    return value === "0" || value === "1" ? value : "";
  }
  window.namiBlur = function () {
    if (blurAsked()) { return blurAsked() === "1"; }
    if (window.matchMedia && window.matchMedia("(prefers-reduced-transparency: reduce)").matches) { return false; }
    try {
      return Date.now() - Number(window.localStorage.getItem(BLUR_KEY) || 0) > BLUR_REST_MS;
    } catch (error) {
      return true;
    }
  };

  // The frame check: while a finger moves on the page, it takes the time between two frames. After
  // BLUR_FRAMES frames it is done for this load of the page. When more than a quarter of the frames took
  // longer than BLUR_SLOW_MS (2 frames of a 60 Hz screen), it calls `onSlow` (the app turns the blur off)
  // and the device keeps the time of this result.
  var BLUR_FRAMES = 120;
  var BLUR_SLOW_MS = 34;
  window.namiBlurWatch = function (onSlow) {
    if (blurAsked() || !window.namiBlur()) { return; }
    var times = [];
    var last = 0;
    var moving = false;
    var done = false;
    function frame(now) {
      if (done || !moving) { last = 0; return; }
      if (last) { times.push(now - last); }
      last = now;
      if (times.length < BLUR_FRAMES) { window.requestAnimationFrame(frame); return; }
      done = true;
      times.sort(function (a, b) { return a - b; });
      if (times[Math.floor(BLUR_FRAMES * 0.75)] > BLUR_SLOW_MS) {
        try { window.localStorage.setItem(BLUR_KEY, String(Date.now())); } catch (error) { /* no storage: the check runs again on the next load */ }
        onSlow();
      }
    }
    window.addEventListener("touchmove", function () {
      if (!moving && !done) { moving = true; window.requestAnimationFrame(frame); }
    }, { capture: true, passive: true });
    function stop() { moving = false; }
    window.addEventListener("touchend", stop, true);
    window.addEventListener("touchcancel", stop, true);
  };

  // A page of a provider outside the app: the browser of Telegram, or a new tab with no opener.
  // Only an https address opens; the addresses come from the static presets of the server.
  window.namiOpen = function (url) {
    if (typeof url !== "string" || url.indexOf("https://") !== 0) { return; }
    var app = tg();
    if (app && typeof app.openLink === "function") { app.openLink(url); } else { window.open(url, "_blank", "noopener"); }
  };
}());
