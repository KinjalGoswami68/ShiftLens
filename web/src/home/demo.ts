// The demo panel: types each tab letter by letter with a blinking cursor, moves to the next tab by
// itself, pauses on hover / focus / tap, has a replay button. Starts when it scrolls into view and
// stops its frame loop when off screen, paused or the tab is hidden. Reduced motion: the finished
// text of the chosen tab, no typing and no auto-advance. No libraries.
import { TABS, plain, type Line, type Tab } from "./script";

const NEXT_TAB_MS = 2800;      // pause on a finished tab before the next one
const LOOP_MS = 4500;          // after the last tab, before starting over

interface Job { span: HTMLSpanElement; text: string }
interface Row { el: HTMLDivElement; jobs: Job[]; line: Line }

export function mountDemo(root: HTMLElement, reduced: boolean) {
  const tabsEl = root.querySelector<HTMLElement>("[data-tabs]")!;
  const screen = root.querySelector<HTMLElement>("[data-screen]")!;
  const sr = root.querySelector<HTMLElement>("[data-sr]")!;
  const panel = root.querySelector<HTMLElement>('[role="tabpanel"]')!;
  const replay = root.querySelector<HTMLButtonElement>("[data-replay]")!;
  const state = root.querySelector<HTMLElement>("[data-state]")!;
  const caret = document.createElement("span");
  caret.className = "caret"; caret.setAttribute("aria-hidden", "true");

  const buttons = TABS.map((t, i) => {
    const b = document.createElement("button");
    b.type = "button"; b.setAttribute("role", "tab"); b.id = `demo-tab-${t.id}`; b.textContent = t.label;
    b.setAttribute("aria-controls", "demo-screen");
    b.addEventListener("click", () => { userPaused = false; show(i, true); });
    b.addEventListener("keydown", e => {
      const k = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
      if (!k) return;
      e.preventDefault(); const j = (i + k + TABS.length) % TABS.length; buttons[j].focus(); show(j, true);
    });
    tabsEl.append(b); return b;
  });

  let cur = 0, rows: Row[] = [], li = 0, ji = 0, ci = 0, lineOn = false, armed = false;
  let waitUntil = 0, last = 0, carry = 0, done = false, nextAt = 0;
  let visible = false, hovered = false, userPaused = false, started = false, raf = 0;

  function build(t: Tab, full: boolean) {
    screen.textContent = "";
    rows = t.lines.map(line => {
      const el = document.createElement("div");
      el.className = "ln" + (line.gap ? " gap" : "") + (line.dot ? " dot " + line.dot : "") + (line.prompt ? " pr" : "");
      if (line.prompt) { const p = document.createElement("span"); p.className = "ps"; p.textContent = line.prompt; el.append(p); }
      const jobs = line.segs.map(([text, cls]) => {
        const span = document.createElement("span");
        if (cls) span.className = cls;
        if (full) span.textContent = text;
        el.append(span); return { span, text };
      });
      if (full) screen.append(el);
      return { el, jobs, line };
    });
    sr.textContent = plain(t);
  }

  function show(i: number, byUser = false) {
    cur = i; li = ji = ci = 0; carry = 0; done = false; lineOn = armed = false;
    buttons.forEach((b, k) => { b.setAttribute("aria-selected", String(k === i)); b.tabIndex = k === i ? 0 : -1; });
    panel.setAttribute("aria-labelledby", buttons[i].id);
    if (reduced) { build(TABS[i], true); setState(); return; }
    build(TABS[i], false);
    waitUntil = performance.now() + (byUser ? 150 : 350);
    setState(); kick();
  }

  const running = () => started && visible && !hovered && !userPaused && !document.hidden;
  function setState() {
    if (reduced) { state.textContent = `${cur + 1}/${TABS.length}`; return; }
    state.textContent = !running() && started ? "paused" : `${cur + 1}/${TABS.length}`;
    root.classList.toggle("paused", started && !running());
  }
  function kick() { if (!raf && running()) { last = performance.now(); raf = requestAnimationFrame(frame); } }

  function frame(now: number) {
    raf = 0;
    if (!running()) { setState(); return; }
    const dt = Math.min(64, now - last); last = now;
    if (done) {
      if (now >= nextAt) show((cur + 1) % TABS.length);
      else raf = requestAnimationFrame(frame);
      return;
    }
    if (now >= waitUntil) step(dt);
    raf = requestAnimationFrame(frame);
  }

  function step(dt: number) {
    const now = performance.now();
    let row = rows[li];
    if (!row) { finish(); return; }
    if (!lineOn) {                                   // a new line: its pause first, then it appears
      if (!armed && row.line.wait) { armed = true; waitUntil = now + row.line.wait; return; }
      armed = false; lineOn = true; carry = 0;
      screen.append(row.el); screen.scrollTop = screen.scrollHeight;
    }
    const cps = row.line.cps ?? 120;
    let budget: number;
    if (cps === 0) budget = Infinity; else { carry += (dt / 1000) * cps; budget = Math.floor(carry); carry -= budget; }
    while (budget > 0) {
      const job = row.jobs[ji];
      if (!job) break;
      const take = Math.min(budget, job.text.length - ci);
      ci += take; budget -= take;
      job.span.textContent = job.text.slice(0, ci);
      job.span.after(caret);
      if (ci >= job.text.length) { ji++; ci = 0; }
    }
    if (ji >= row.jobs.length) {                     // line done
      li++; ji = ci = 0; lineOn = false;
      screen.scrollTop = screen.scrollHeight;
      if (!rows[li]) finish();
    }
  }

  function finish() {
    done = true;
    rows.at(-1)?.el.append(caret);
    nextAt = performance.now() + (cur === TABS.length - 1 ? LOOP_MS : NEXT_TAB_MS);
  }

  // pause on hover (mouse), on keyboard focus inside, and on a tap of the screen (touch)
  root.addEventListener("pointerenter", e => { if (e.pointerType === "mouse") { hovered = true; setState(); } });
  root.addEventListener("pointerleave", e => { if (e.pointerType === "mouse") { hovered = false; setState(); kick(); } });
  screen.addEventListener("click", e => {
    if ((e as PointerEvent).pointerType === "mouse") return;
    userPaused = !userPaused; setState(); kick();
  });
  replay.addEventListener("click", () => { userPaused = false; hovered = false; started = true; show(0, true); });
  document.addEventListener("visibilitychange", () => { setState(); kick(); });

  show(0);
  if (reduced) return;
  const io = new IntersectionObserver(es => {
    for (const e of es) { visible = e.isIntersecting; if (visible) started = true; }
    setState(); kick();
  }, { threshold: 0.2 });
  io.observe(root);
}
