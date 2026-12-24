// The loading screen while the wasm of the app loads: a bar that fills with the downloaded bytes.
// From the example app of miuix (https://github.com/compose-miuix-ui/miuix, tag v0.9.5-rc02,
// example/web/src/webMain/resources/index.html): Copyright 2025, compose-miuix-ui contributors,
// SPDX-License-Identifier: Apache-2.0. Changes for Nami: a file of its own (the CSP allows no inline script),
// the element IDs of this page, no logo and no label, and no block of a font host.
// bridge.js ends it: namiStarted() calls namiLoading.finish(). The start check of bridge.js does not use it.
(function () {
  "use strict";
  var origFetch = window.fetch;
  var loaded = 0;
  var total = 0;
  var sawLength = false;
  var finished = false;
  var indeterminate = false;
  var reachedHundred = false;
  var bar = null;
  var percent = null;
  var shown = 0;
  var target = 0;

  // Only the heavy payload (the wasm files and the modules of skiko) moves the bar.
  function shouldTrack(url) {
    return /\.(wasm|mjs)(\?|#|$)/.test(url);
  }

  function setIndeterminate(on) {
    if (indeterminate === on) { return; }
    indeterminate = on;
    var root = document.getElementById("wait");
    if (root) { root.classList.toggle("indeterminate", on); }
    if (on && bar) { bar.style.width = ""; } // the CSS animation has the width now
  }

  function tick() {
    if (finished) { return; }
    if (!bar) { bar = document.getElementById("wait-fill"); }
    if (!percent) { percent = document.getElementById("wait-percent"); }
    if (sawLength && total > 0) {
      var part = loaded / total;
      if (part > 1) { part = 1; }
      if (part > target) { target = part; }
    }
    shown += (target - shown) * 0.12; // ease toward the target, never a step back
    if (!indeterminate) {
      if (target >= 1 && shown >= 0.995) {
        shown = 1;
        if (bar) { bar.style.width = "100%"; }
        if (percent) { percent.textContent = "100%"; }
        if (!reachedHundred) {
          reachedHundred = true;
          // All bytes are here and the app starts: the bar moves from side to side.
          setTimeout(function () { if (!finished) { setIndeterminate(true); } }, 200);
        }
      } else {
        if (bar) { bar.style.width = (shown * 100).toFixed(1) + "%"; }
        if (percent) { percent.textContent = Math.round(shown * 100) + "%"; }
      }
    }
    window.requestAnimationFrame(tick);
  }

  window.fetch = function (input, init) {
    var url;
    try { url = typeof input === "string" ? input : input.url; } catch (error) { url = ""; }
    if (!url || !shouldTrack(url)) { return origFetch(input, init); }
    return origFetch(input, init).then(function (resp) {
      try {
        if (!resp || !resp.body || !resp.ok) { return resp; }
        var len = resp.headers.get("content-length");
        if (len) {
          total += parseInt(len, 10) || 0;
          sawLength = true;
        }
        var reader = resp.body.getReader();
        var stream = new ReadableStream({
          start: function (controller) {
            function pump() {
              reader.read().then(function (r) {
                if (r.done) { controller.close(); return; }
                loaded += r.value.byteLength;
                controller.enqueue(r.value);
                pump();
              }).catch(function (error) { controller.error(error); });
            }
            pump();
          }
        });
        // The headers stay (instantiateStreaming needs Content-Type: application/wasm).
        return new Response(stream, { status: resp.status, statusText: resp.statusText, headers: resp.headers });
      } catch (error) {
        return resp; // the bar must never break the load
      }
    });
  };

  // No Content-Length (gzip, or a proxy): the bar moves from side to side.
  setTimeout(function () { if (!finished && !sawLength) { setIndeterminate(true); } }, 1200);

  window.namiLoading = {
    finish: function () {
      finished = true;
      var root = document.getElementById("wait");
      if (root) {
        root.classList.add("hidden");
        setTimeout(function () { if (root.parentNode) { root.parentNode.removeChild(root); } }, 300);
      }
    }
  };

  window.requestAnimationFrame(tick);
}());
