// Records the product demo: one incident from upstream alert to verified recovery, driven through the
// real UI against a real backend. Every click is a real user action; every state change comes from the
// backend. Captions are an overlay added by this script, and the second caption line shows the last
// write request the UI actually sent and the status the backend actually returned.
//
// Usage (backend and a production frontend build must be running, see docs/DEMO.md):
//   node scripts/record_demo.mjs
// Environment:
//   VRA_FRONTEND_URL  default http://localhost:3000
//   VRA_BACKEND_URL   default http://127.0.0.1:8000 (used once, to reset the synthetic demo data)
//   VRA_DEMO_OUT      default ./demo-out (gitignored); receives the .webm and a step log
//   VRA_DEMO_CUT      "primary" (default, about 65 s) or "extended" (adds a second refused closure
//                     at 30/30 cycles while quality evidence is missing, and slower pacing)
//   CHROME_PATH       optional Chromium executable, when Playwright's bundled build is not installed
//   VRA_DEMO_CHROME_ARGS  optional space-separated Chromium flags
//   VRA_DEMO_MOTION   "full" to record without prefers-reduced-motion (default: reduced)
//   VRA_DEMO_WINDOW   browser window size "w,h" that yields a 1280x720 page (default 1298,816)

import fs from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const require = createRequire(path.join(ROOT, "frontend", "package.json"));
const { chromium } = require("playwright");

const FRONTEND = process.env.VRA_FRONTEND_URL || "http://localhost:3000";
const BACKEND = process.env.VRA_BACKEND_URL || "http://127.0.0.1:8000";
const OUT = path.resolve(process.env.VRA_DEMO_OUT || path.join(ROOT, "demo-out"));
// The app is laid out for a laptop screen. A 1280x720 window drawn at device scale 1.5 fills a 1920x1080
// frame with the UI and keeps text readable when the video is scaled down to 1280 wide. Playwright's
// video ignores the emulated deviceScaleFactor, so the scale comes from Chromium flags and the window
// size (WINDOW includes the browser frame around the 1280x720 page; checked at start).
const VIEWPORT = { width: 1280, height: 720 };
const SCALE = 1.5;
const VIDEO_SIZE = { width: VIEWPORT.width * SCALE, height: VIEWPORT.height * SCALE };
const WINDOW = process.env.VRA_DEMO_WINDOW || "1298,816";
const INCIDENT = "INC-7731"; // created by triaging ALERT-7731 during the recording
const EXTENDED = process.env.VRA_DEMO_CUT === "extended";
const PACE = EXTENDED ? 1.5 : 1.2; // multiplies every scripted pause

fs.mkdirSync(OUT, { recursive: true });
const t0 = Date.now();
const steps = [];
const log = (msg) => {
  const line = `[${((Date.now() - t0) / 1000).toFixed(1)}s] ${msg}`;
  steps.push(line);
  console.log(line);
};

// ── caption overlay (installed on every page load) ───────────────────────────────────────────────
// The captions sit in their own band at the bottom of the page. The app shell is shrunk by the band's
// height, so a caption never covers the status strip, a button or a panel (review 4 found overlaps when
// the caption floated over the app).
const CAPTION_BAND_PX = 62;
function installCaptionOverlay(band) {
  const mount = () => {
    if (document.getElementById("__demo_caption")) return;
    const style = document.createElement("style");
    style.textContent = `.app-canvas.h-screen{height:calc(100vh - ${band}px)!important}`;
    document.head.appendChild(style);
    const box = document.createElement("div");
    box.id = "__demo_caption";
    box.setAttribute("aria-hidden", "true");
    box.style.cssText = [
      "position:fixed", "left:0", "right:0", "bottom:0", `height:${band}px`, "box-sizing:border-box",
      "z-index:2147483647", "padding:9px 24px", "background:#07090e",
      "border-top:1px solid rgba(255,255,255,0.14)",
      "font-family:Inter,system-ui,sans-serif", "pointer-events:none", "display:none",
    ].join(";");
    box.innerHTML =
      '<div id="__demo_caption_main" style="color:#f4f6fb;font-size:16px;font-weight:600;line-height:1.35"></div>' +
      '<div id="__demo_caption_sub" style="margin-top:4px;color:#9fb0c8;font:11px/1.3 ui-monospace,Consolas,monospace"></div>';
    document.body.appendChild(box);
    const s = window.__demoCaptionState;
    if (s) window.__demoSetCaption(s.main, s.sub);
  };
  window.__demoSetCaption = (main, sub) => {
    window.__demoCaptionState = { main, sub };
    const box = document.getElementById("__demo_caption");
    if (!box) return;
    if (main !== undefined && main !== null) document.getElementById("__demo_caption_main").textContent = main;
    if (sub !== undefined && sub !== null) document.getElementById("__demo_caption_sub").textContent = sub;
    box.style.display = "block";
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mount);
  else mount();
}

async function main() {
  // Fresh synthetic data so the recording always starts from the same state.
  const reset = await fetch(`${BACKEND}/api/demo/reset`, { method: "POST" });
  if (!reset.ok) throw new Error(`demo reset failed: ${reset.status}`);
  log("backend demo data reset");

  const browser = await chromium.launch({
    executablePath: process.env.CHROME_PATH || undefined,
    // Optional extra Chromium flags, e.g. GPU rasterisation on a busy machine.
    args: [
      `--force-device-scale-factor=${SCALE}`,
      `--window-size=${WINDOW}`,
      ...(process.env.VRA_DEMO_CHROME_ARGS || "").split(" ").filter(Boolean),
    ],
  });

  // Warm the production server's routes outside the recording so the video has no first-compile stalls.
  {
    const warm = await browser.newPage({ viewport: null });
    for (const p of ["/alerts", "/missions", "/missions/INC-2841?tab=timeline"]) {
      await warm.goto(FRONTEND + p, { waitUntil: "networkidle" });
    }
    await warm.close();
  }

  const context = await browser.newContext({
    viewport: null, // the window itself is the viewport; see WINDOW
    // The app honours prefers-reduced-motion (the ambient background freezes, transitions are instant).
    // Recording with it keeps the run's length stable on a loaded machine. VRA_DEMO_MOTION=full disables it.
    reducedMotion: process.env.VRA_DEMO_MOTION === "full" ? "no-preference" : "reduce",
    recordVideo: { dir: OUT, size: VIDEO_SIZE },
  });
  await context.addInitScript(() => {
    // Start as the supervisor; role switches during the demo are real clicks on the role switcher.
    if (!sessionStorage.getItem("__demo_init")) {
      localStorage.setItem("vra-role", "supervisor");
      sessionStorage.setItem("__demo_init", "1");
    }
  });
  await context.addInitScript(installCaptionOverlay, CAPTION_BAND_PX);
  const page = await context.newPage();

  page.on("pageerror", (e) => log(`PAGE ERROR ${e.message}`));
  // Second caption line: the real write request and the real response status.
  page.on("response", async (res) => {
    const req = res.request();
    if (req.method() === "GET" || !res.url().includes("/api/")) return;
    const p = new URL(res.url()).pathname;
    const line = `UI → ${req.method()} ${p} → ${res.status()}`;
    log(line);
    await page.evaluate((l) => window.__demoSetCaption?.(null, l), line).catch(() => {});
  });

  const pause = (s) => page.waitForTimeout(s * 1000 * PACE);
  const caption = async (text) => {
    log(`CAPTION ${text}`);
    await page.evaluate((t) => window.__demoSetCaption(t, ""), text);
  };
  // Playwright's video has no cursor, so a click is just the click (it scrolls the target into view).
  const click = async (locator, what) => {
    await locator.click();
    log(`click ${what}`);
  };
  const button = (name) => page.getByRole("button", { name, exact: true });
  const tab = (name) => page.getByRole("tab", { name, exact: true });
  const waitText = (text, timeout = 20_000) => page.getByText(text, { exact: false }).first().waitFor({ timeout });
  // Wait until every "N/30 stable cycles" on screen agrees on N, so no panel lags the header in a frame.
  const waitStreak = (n, timeout = 20_000) =>
    page.waitForFunction((want) => {
      const found = [...document.body.innerText.matchAll(/(\d+)\/30 stable/g)].map((m) => Number(m[1]));
      return found.length > 0 && found.every((v) => v === want);
    }, n, { timeout });

  // The workspace scrolls inside <main id="main">. Put a section `offset` px below the top of main.
  const reveal = async (locator, offset = 230) => {
    await locator.first().evaluate((el, off) => {
      const main = document.getElementById("main");
      const top = el.getBoundingClientRect().top - main.getBoundingClientRect().top;
      main.scrollBy({ top: top - off, behavior: "smooth" });
    }, offset);
    await pause(0.5);
  };
  const scrollTop = async () => {
    await page.evaluate(() => document.getElementById("main")?.scrollTo({ top: 0, behavior: "smooth" }));
    await pause(0.4);
  };
  const switchRole = async (label) => {
    await click(page.getByRole("button", { name: "Switch role" }), "role switcher");
    await pause(0.3);
    await click(page.getByRole("button", { name: new RegExp(`^${label}`) }), `role ${label}`);
    await pause(0.3);
  };
  const submitEvidence = async (label, value) => {
    const row = page.locator("div.rounded-lg.border", { hasText: label }).filter({ has: button("Submit") }).first();
    await reveal(row, 260);
    await click(row.getByRole("button", { name: "Submit" }), `submit ${label}`);
    const dialog = page.getByRole("dialog");
    await dialog.waitFor();
    const input = dialog.locator("input");
    if (value !== undefined && (await input.count()) > 0) {
      await input.first().fill(String(value));
    } else if (value !== undefined) {
      await click(dialog.getByRole("button", { name: String(value), exact: true }), `choose ${value}`);
    }
    await pause(0.3);
    await click(dialog.getByRole("button", { name: "Submit evidence" }), "submit evidence");
    await dialog.waitFor({ state: "detached" });
    await pause(0.4);
  };
  const signOff = async (label) => {
    // A completion sign-off is an explicit choice, not typed text.
    const row = page.locator("div.rounded-lg.border", { hasText: label }).filter({ has: button("Submit") }).first();
    await reveal(row, 260);
    await click(row.getByRole("button", { name: "Submit" }), `submit ${label}`);
    const dialog = page.getByRole("dialog");
    await dialog.waitFor();
    await click(dialog.getByRole("button", { name: "Work completed", exact: true }), "work completed");
    await pause(0.3);
    await click(dialog.getByRole("button", { name: "Submit evidence" }), "submit evidence");
    await dialog.waitFor({ state: "detached" });
    await pause(0.4);
  };
  const advance = async (n) => {
    // n cycles using the UI's own buttons (Advance 5 / Advance 1 cycle). click() waits until enabled.
    let left = n;
    while (left > 0) {
      const step = left >= 5 ? 5 : 1;
      const done = page.waitForResponse((r) => r.url().includes("/advance") && r.request().method() === "POST");
      await (step === 5 ? button("Advance 5") : button("Advance 1 cycle")).click();
      await done;
      left -= step;
      await pause(0.2);
    }
    log(`advanced ${n} cycles`);
  };

  const inner = await page.evaluate(() => [innerWidth, innerHeight, devicePixelRatio]);
  if (inner[0] !== VIEWPORT.width || inner[1] !== VIEWPORT.height || inner[2] !== SCALE) {
    throw new Error(`page is ${inner.join("x")}, want ${VIEWPORT.width}x${VIEWPORT.height}@${SCALE}; set VRA_DEMO_WINDOW`);
  }

  // ── 1. incident ────────────────────────────────────────────────────────────────────────────────
  await page.goto(`${FRONTEND}/alerts`, { waitUntil: "networkidle" });
  await button("Triage with agent").waitFor();
  await caption("Incident: an upstream alert reports fault F27 on Line 4. Vibration and scrap are rising.");
  log("STORY START");
  await pause(3.0);

  // ── 2. agent-assisted investigation ────────────────────────────────────────────────────────────
  await click(button("Triage with agent"), "triage");
  await page.waitForURL(`**/missions/${INCIDENT}?tab=diagnosis`, { waitUntil: "commit" });
  await button("Accept & record intervention").waitFor();
  await caption("No model is configured, so the diagnosis is a deterministic template. It ranks two causes and cites its sources.");
  await reveal(page.getByText(/root cause/i), 250);
  await pause(2.2);

  // ── 3. proposed corrective action, human boundary ─────────────────────────────────────────────
  await reveal(button("Accept & record intervention"), 520);
  await caption("It proposes one corrective action. A supervisor accepts it. The agent cannot accept its own diagnosis.");
  await pause(2.6);
  await click(button("Accept & record intervention"), "accept diagnosis");
  await button("Draft recovery contract").waitFor();

  // ── 4. recovery contract ───────────────────────────────────────────────────────────────────────
  await scrollTop();
  await caption("The agent drafts a Recovery Contract: the conditions, evidence and approvals that prove recovery.");
  await click(button("Draft recovery contract"), "draft contract");
  await button("Review & approve contract").waitFor();
  await click(tab("Recovery Contract"), "contract tab");
  await reveal(page.getByText(/stable cycles/i), 300);
  await pause(1.6);
  await caption("A supervisor reviews and approves it. Monitoring stays locked until the technician's evidence is in.");
  await click(button("Review & approve contract"), "review and approve");
  await page.getByText(/Technician: Submit the required evidence/).first().waitFor();
  await pause(1.2);

  // ── 5. recovery evidence from the technician ──────────────────────────────────────────────────
  await scrollTop();
  await caption("The technician signs the repair off, then measures. A reading must postdate that sign-off.");
  await switchRole("Technician");
  await click(tab("Evidence"), "evidence tab");
  await signOff("completion");
  await submitEvidence("Post-alignment", 3.6);

  // ── 6. monitoring the post-repair trajectory ─────────────────────────────────────────────────
  await scrollTop();
  await caption("The supervisor starts monitoring.");
  await switchRole("Supervisor");
  await click(button("Begin recovery monitoring"), "begin monitoring");
  await button("Advance 5").waitFor();
  await click(tab("Verification Timeline"), "timeline tab");
  await caption("Monitoring counts post-repair cycles. In demo mode they come from a plant model, labelled synthetic. Advanced on click.");
  await advance(5);
  await waitStreak(5); // every panel shows the same count before the next caption describes it
  await pause(1.4);
  await reveal(page.getByText(/Expected vs actual/i), 215);
  await advance(11);
  await waitStreak(16);
  // The caption quotes the forecast's own badge: wait for it and scroll it into view under the action bar.
  await page.getByText("relapse predicted").first().waitFor({ timeout: 8_000 });
  await reveal(page.getByText("Recovery forecast"), 130);
  await caption("16 clean cycles. Every threshold holds, but the advisory forecast says relapse predicted. It cannot decide.");
  await pause(2.6);

  // ── 7. premature "recovered" claim is blocked ─────────────────────────────────────────────────
  await scrollTop();
  await caption("A supervisor tries to close it as recovered. The gateway refuses: only the evaluator can close it.");
  await click(button("Close as recovered"), "close as recovered");
  await waitText("Closure refused by the action gateway");
  await pause(4.0);

  // ── 8. the relapse proves the refusal right ───────────────────────────────────────────────────
  await caption("One more cycle.");
  await advance(1);
  await waitText("Recovery Contract violated at cycle 17");
  // Caption the relapse the moment it is on screen, not after the scroll below.
  await caption("Cycle 17: F27 recurs, the relapse the forecast predicted. The contract is violated and the incident reopens.");
  // The advisory forecast has nothing to forecast once the incident reopens; its panel unmounts on the next
  // poll and the page shifts. Scroll only after that, so the violation stays in view above the caption.
  await page.getByText("Recovery forecast").first().waitFor({ state: "detached", timeout: 8_000 }).catch(() => {});
  await reveal(page.getByText("Recovery Contract violated at cycle 17"), 330);
  await pause(2.4);

  // ── 9. contingency: approve exactly this scope ────────────────────────────────────────────────
  await scrollTop();
  await caption("The agent activates the bearing contingency. A supervisor approves this scope only, never machine control.");
  await click(button("Approve bearing contingency"), "approve contingency");
  const dialog = page.getByRole("dialog");
  await dialog.waitFor();
  await pause(2.0);
  await click(dialog.getByRole("checkbox"), "acknowledge scope");
  const approved = page.waitForResponse((r) => r.url().includes("/contingency/approve") && r.request().method() === "POST");
  await click(dialog.getByRole("button", { name: "Approve contingency" }), "confirm contingency");
  await approved;
  await dialog.waitFor({ state: "detached" });

  // ── 10. second repair and its evidence ────────────────────────────────────────────────────────
  await caption("The technician replaces the bearing, signs it off, records the new measurement and completes the job.");
  await switchRole("Technician"); // only the technician completes the contingency work
  // Completion is offered only once the evidence is in; until then the next action names the evidence.
  await waitText("Submit the required evidence");
  await click(tab("Evidence"), "evidence tab");
  await signOff("completion");
  await submitEvidence("Post-replacement", 3.1);
  await scrollTop();
  await button("Complete bearing replacement").waitFor();
  await click(button("Complete bearing replacement"), "complete bearing replacement");
  await switchRole("Supervisor"); // only a supervisor or plant admin advances the window
  await button("Advance 5").waitFor();

  // ── 11. second verification window ────────────────────────────────────────────────────────────
  await click(tab("Verification Timeline"), "timeline tab");
  await caption("Second verification window: 30 cycles with no recurrence. (Shortened: cycles advance on click.)");
  await advance(30);
  await waitStreak(30);
  if (EXTENDED) {
    await caption("30 stable cycles. Closing is still refused: first-piece quality evidence is missing.");
    await click(button("Close as recovered"), "close as recovered");
    await waitText("quality evidence pending");
    await pause(3.0);
  }

  // ── 12. quality evidence and release, then verified recovery ──────────────────────────────────
  await caption("Machine conditions alone do not close it. The quality engineer passes the first piece and releases.");
  await switchRole("Quality Engineer");
  await click(tab("Evidence"), "evidence tab");
  await submitEvidence("First-piece", "pass");
  await scrollTop();
  const released = page.waitForResponse((r) => r.url().includes("/decide") && r.request().method() === "POST");
  await click(button("Release quality"), "release quality");
  await released;
  await waitText("closes on the next clean cycle"); // not "verified" yet: the incident is still open
  await caption("Every gate passes, but nothing says verified until the next evaluated cycle closes the incident.");
  await pause(2.4);
  await switchRole("Supervisor");
  await scrollTop();
  // The closing step is on screen: its caption, the Advance click and its request line, then the result.
  await caption("The supervisor advances one more cycle. The evaluator re-checks every gate and closes it.");
  await pause(1.2);
  await advance(1);
  await waitText("Recovery verified");
  await pause(1.8);  // the request line for the closing Advance stays up beside "Recovery verified"
  await caption("Verified recovery: before and after, the reopened first attempt, and a label saying the cycles were synthetic.");
  await click(tab("Outcome"), "outcome tab");
  await reveal(page.getByText(/Production recovery verified/i), 215);
  await pause(4.6);
  log("STORY END");

  const video = page.video();
  await context.close();
  await browser.close();
  const raw = await video.path();
  const target = path.join(OUT, "vra-demo-raw.webm");
  fs.renameSync(raw, target);
  fs.writeFileSync(path.join(OUT, "steps.log"), steps.join("\n") + "\n");
  log(`video: ${target}`);
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
