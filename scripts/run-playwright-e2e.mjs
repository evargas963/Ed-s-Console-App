/**
 * Single entrypoint for Playwright E2E:
 * 1) Fail-fast environment validation (Node, npm, deps, CLI, Chromium)
 * 2) npx playwright test
 *
 * Usage: npm run test:e2e
 */
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { logDir, runWithFileSink } from "./run-pytest-full.mjs";

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");

// The Playwright CLI itself, spawned with this Node binary and a real argv array, no shell
// and no npx (`npx playwright` resolves to this same cli.js): every argument the caller
// forwards reaches it as one exact array element that nothing re-parses, on any platform.
const PLAYWRIGHT_CLI = path.join(root, "node_modules", "@playwright", "test", "cli.js");

function fail(msg) {
  console.error("[test:e2e] " + msg);
  process.exit(1);
}

function ensurePlaywrightReady() {
  if (!fs.existsSync(path.join(root, "package.json"))) {
    fail("package.json not found — run from repo root.");
  }
  let r = spawnSync("node", ["--version"], { encoding: "utf8" });
  if (r.status !== 0) {
    fail("node not on PATH. Install Node.js LTS from https://nodejs.org/");
  }
  // Shell commands are handed over as one string: Node 24 (DEP0190) warns on an args
  // array under `shell: true`, and that warning would land on the terminal.
  r = spawnSync("npm --version", { encoding: "utf8", shell: true });
  if (r.status !== 0) {
    fail("npm not on PATH — Node.js install should include npm.");
  }
  const pwDir = path.join(root, "node_modules", "@playwright", "test");
  if (!fs.existsSync(pwDir)) {
    fail("Playwright not installed — run: npm install");
  }
  r = spawnSync("npx playwright --version", {
    cwd: root,
    encoding: "utf8",
    shell: true,
  });
  if (r.status !== 0) {
    fail(
      "npx playwright --version failed.\n" +
        // each of what it said that it said: the spawn's error, its stderr, its stdout
        [r.error?.message, r.stderr, r.stdout].filter(Boolean).join("\n") +
        "\nFix: npm install in repo root.",
    );
  }
  // a browser download prints unbounded progress; it goes to the log too
  const installCode = runWithFileSink(
    "playwright-install",
    "npx",
    ["playwright", "install", "chromium"],
    {
      logPath: path.join(logDir(), "test_e2e_install_last.log"),
      cwd: root,
      shell: true,
      tailBytes: 0,
    },
  );
  if (installCode !== 0) {
    fail(
      "playwright install chromium failed (browser binaries required).\n" +
        "Fix: check network; on Linux try: npx playwright install-deps chromium",
    );
  }
}

function main() {
  ensurePlaywrightReady();

  const e2eRuntime = fs.mkdtempSync(path.join(os.tmpdir(), "ed-console-e2e-"));
  const e2eEnv = {
    ...process.env,
    ED_RUNTIME_ROOT: e2eRuntime,
  };
  delete e2eEnv.STREAM_CAPTURE_DB_PATH;

  console.log(`[test:e2e] isolated runtime: ${e2eRuntime}`);
  const forwardedArgs = process.argv.slice(2);
  if (forwardedArgs.length) {
    console.log(`[test:e2e] forwarding native selection arguments: ${forwardedArgs.join(" ")}`);
  }
  // The Playwright run (and the uvicorn webServer output it relays) goes to a log file, never
  // to this process's terminal pipe — a reader that stops draining cannot block the run. Only
  // the bounded tail is echoed, and on a failed run Playwright's failure reports with it, so a CI
  // log says why a test failed. No shell (see PLAYWRIGHT_CLI above).
  const logPath = path.join(logDir(), "test_e2e_last.log");
  let exitCode;
  try {
    exitCode = runWithFileSink(
      "test:e2e",
      process.execPath,
      [PLAYWRIGHT_CLI, "test", ...forwardedArgs],
      {
        logPath,
        cwd: root,
        env: e2eEnv,
        tailBytes: 700,
      },
    );
  } finally {
    fs.rmSync(e2eRuntime, { recursive: true, force: true });
    console.log(`[test:e2e] removed isolated runtime: ${e2eRuntime}`);
  }
  if (exitCode !== 0) {
    printFailureReports(logPath);
    process.exit(exitCode);
  }
  // The run's exit code is its proof, and required CI executes this runner directly; no
  // success marker is written. `npm run test:all` runs E2E first.
}

// the most lines of failure reports a failed run echoes (the log keeps every line)
const FAILURE_LINES = 400;

// Playwright's numbered failure reports ("  1) tests/e2e/x.spec.js:24:3 › ..." through the
// summary), from the run's log, without the console server's own lines it relays.
export function printFailureReports(logPath) {
  const lines = fs.readFileSync(logPath, "utf8").split(/\r?\n/);
  const first = lines.findIndex((line) => /^\s+1\) /.test(line));
  if (first === -1) {
    console.log("[test:e2e] the log holds no numbered failure report; see the tail above");
    return;
  }
  const report = lines.slice(first).filter((line) => !line.includes("[WebServer]"));
  console.log(
    `[test:e2e] failure reports (${Math.min(report.length, FAILURE_LINES)} of ${report.length} lines):`,
  );
  for (const line of report.slice(0, FAILURE_LINES)) console.log(line);
}

// Run only when invoked directly (`node scripts/run-playwright-e2e.mjs ...`), never as a
// side effect of another module importing this file.
const isMainModule = process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href;
if (isMainModule) {
  main();
}
