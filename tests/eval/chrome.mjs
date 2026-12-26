// The one way to start Chrome for a program of this folder: `openChrome` gives it a folder of its own for the profile
// and for its temporary files, and removes that folder at the end. Chrome leaves a folder `com.google.Chrome.*` in the
// temp folder at each start, also when it ends in a normal way.
import { spawn } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

// Chrome puts a socket at <folder>/com.google.Chrome.<6>/SingletonSocket, and Linux permits 107 characters for the path
// of a socket. With a folder of 70 characters Chrome 159 stopped with SIGABRT; with 66 it started.
const FOLDER_MAX = 66;

function newFolder() {
  const name = "nami-chrome-";
  const base = join(tmpdir(), name).length + 6 > FOLDER_MAX ? "/tmp" : tmpdir();
  return mkdtempSync(join(base, name));
}

/** Start headless Chrome (the program of the variable CHROME, or google-chrome) with `flags`.
 * Returns the process, the folder of its profile, and `close()`. `close()` also runs when this program ends: after an
 * error, process.exit(), Ctrl+C or SIGTERM. Only SIGKILL of this program leaves the folder. */
export function openChrome(flags) {
  const folder = newFolder();
  const profile = join(folder, "profile");
  // A process group of its own: `close` then ends the children of Chrome too, and none of them writes into the folder.
  const chrome = spawn(process.env.CHROME || "google-chrome",
    ["--headless=new", "--no-sandbox", "--enable-unsafe-swiftshader", `--user-data-dir=${profile}`, ...flags, "about:blank"],
    { stdio: "ignore", detached: true, env: { ...process.env, TMPDIR: folder } });
  chrome.on("error", (error) => { console.error(`Chrome did not start: ${error.message}`); process.exit(1); });
  let open = true;
  const close = () => {
    if (!open) { return; }
    open = false;
    try { process.kill(-chrome.pid, "SIGKILL"); } catch { /* it ended before, or did not start */ }
    rmSync(folder, { recursive: true, force: true, maxRetries: 20, retryDelay: 100 });
  };
  process.on("exit", close);
  for (const [signal, code] of [["SIGINT", 130], ["SIGTERM", 143], ["SIGHUP", 129]]) { process.on(signal, () => process.exit(code)); }
  return { chrome, profile, close };
}
