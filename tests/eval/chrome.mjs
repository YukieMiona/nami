// The one way to start Chrome for a program of this folder: `openChrome` gives it a folder of its own for the profile
// and for its temporary files, and removes that folder at the end. Chrome leaves a folder `com.google.Chrome.*` in the
// temp folder at each start, also when it ends in a normal way.
import { spawn } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

// Chrome puts a socket at <folder>/com.google.Chrome.<6>/SingletonSocket, and Linux permits 107 bytes for the path
// of a socket. With a folder of 70 bytes Chrome 158 stopped with SIGABRT; with 66 it started.
const FOLDER_MAX = 66;

function newFolder() {
  const name = "nami-chrome-";
  const base = Buffer.byteLength(join(tmpdir(), name)) + 6 > FOLDER_MAX ? "/tmp" : tmpdir();
  return mkdtempSync(join(base, name));
}

/** Start headless Chrome (the program of the variable CHROME, or google-chrome) with `flags`.
 * Returns the process, the folder of its profile, and `close()`. `close()` also runs when this program ends: after an
 * error, process.exit(), Ctrl+C or SIGTERM. After SIGKILL of this program the folder stays, and
 * Chrome runs on until a person ends it. */
export function openChrome(flags) {
  const folder = newFolder();
  const profile = join(folder, "profile");
  // A process group of its own: `close` then ends the children of Chrome too. With a kill of the main process only, a
  // child wrote into the folder again, and it stayed after 4 of 5 ends.
  const chrome = spawn(process.env.CHROME || "google-chrome",
    ["--headless=new", "--no-sandbox", "--enable-unsafe-swiftshader", `--user-data-dir=${profile}`, ...flags, "about:blank"],
    { stdio: "ignore", detached: true, env: { ...process.env, TMPDIR: folder } });
  chrome.on("error", (error) => { console.error(`Chrome did not start: ${error.message}`); process.exit(1); });
  let open = true;
  const close = () => {
    if (!open) { return; }
    open = false;
    try { process.kill(-chrome.pid, "SIGKILL"); } catch { /* it ended before, or did not start */ }
    // A child can write until it has ended: the removal tries again.
    try {
      rmSync(folder, { recursive: true, force: true, maxRetries: 20, retryDelay: 100 });
    } catch (error) {
      console.error(`The folder of Chrome stays: ${folder} (${error.code})`);
    }
  };
  process.on("exit", close);
  for (const [signal, code] of [["SIGINT", 130], ["SIGTERM", 143], ["SIGHUP", 129], ["SIGQUIT", 131]]) { process.on(signal, () => process.exit(code)); }
  return { chrome, profile, close };
}

/** The WebSocket address of the first page of a Chrome that `openChrome` started with --remote-debugging-port=0: the free
 * port is in a file of the profile, so a Chrome that runs already is never taken. A first start can take longer than 15 s. */
export async function firstPage({ chrome, profile }) {
  const portFile = join(profile, "DevToolsActivePort");
  for (let i = 0; i < 600; i++) {
    const port = existsSync(portFile) ? readFileSync(portFile, "utf8").split("\n")[0].trim() : "";
    if (port) {
      const page = (await (await fetch(`http://127.0.0.1:${port}/json`)).json()).find((target) => target.type === "page");
      if (page) { return page.webSocketDebuggerUrl; }
    }
    if (chrome.exitCode !== null || chrome.signalCode !== null) { throw new Error(`Chrome stopped with ${chrome.signalCode || `exit code ${chrome.exitCode}`}`); }
    await new Promise((done) => setTimeout(done, 100));
  }
  throw new Error("Chrome did not start in 60 s");
}
