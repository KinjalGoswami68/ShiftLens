import { useCallback, useEffect, useRef, useState, type KeyboardEvent } from "react";
import { TABS, plain, segs } from "./script";

const TICK_MS = 40;          // reference: 2 letters every 40 ms
const PER_TICK = 2;
const HOLD_TICKS = 75;       // about 3 s at the end of a tab, then the next tab
const PHONE = "(max-width: 700px)";

const esc = (t: string) => t.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

/** Finished text of a tab as HTML (reduced motion, and the start of every redraw). */
function fullHtml(tab: number, phone: boolean) {
  return TABS[tab].lines.map(l =>
    `<div class="ln">${segs(l, phone).map(([t, c]) => `<span class="${c ?? "c"}">${esc(t)}</span>`).join("")}</div>`).join("");
}

/** Types a tab into a box letter by letter. Each tick appends the new letters to the current
 *  text node and moves the cursor: no re-render, no rebuilding of what is already there. */
class Typer {
  private line = 0; private seg = 0; private pos = 0; private node: Text | null = null;
  private cur: HTMLSpanElement;
  constructor(private box: HTMLElement, private tab: number, private phone: boolean) {
    box.textContent = "";
    this.cur = document.createElement("span"); this.cur.className = "cur";
    this.newLine();
  }
  private newLine() {
    const d = document.createElement("div"); d.className = "ln";
    this.box.appendChild(d); d.appendChild(this.cur); this.node = null;
  }
  /** Types up to `k` more letters; false once the tab is finished. */
  step(k: number): boolean {
    const lines = TABS[this.tab].lines;
    while (k > 0 && this.line < lines.length) {
      const sg = segs(lines[this.line], this.phone);
      if (this.seg >= sg.length) {                       // end of the line: the newline counts as one letter
        this.line++; this.seg = 0; this.pos = 0; k--;
        if (this.line < lines.length) this.newLine();
        continue;
      }
      const [text, cls] = sg[this.seg];
      if (!this.node) {
        const span = document.createElement("span"); span.className = cls ?? "c";
        this.node = document.createTextNode(""); span.appendChild(this.node);
        this.cur.before(span);
      }
      const take = Math.min(k, text.length - this.pos);
      this.node.appendData(text.slice(this.pos, this.pos + take));
      this.pos += take; k -= take;
      if (this.pos >= text.length) { this.seg++; this.pos = 0; this.node = null; }
    }
    return this.line < lines.length;
  }
}

export function DemoPanel() {
  const [tab, setTab] = useState(0);
  const [phone, setPhone] = useState(false);
  const [still, setStill] = useState(false);
  const [running, setRunning] = useState(false);
  const [restart, setRestart] = useState(0);
  const st = useRef({ typer: null as Typer | null, done: false, hold: 0, tab: 0, phone: false, still: false });
  st.current.tab = tab; st.current.phone = phone; st.current.still = still;
  const held = useRef({ hover: false, focus: false });
  const panel = useRef<HTMLDivElement>(null);
  const out = useRef<HTMLDivElement>(null);
  const typed = useRef<HTMLDivElement>(null);
  const tabs = useRef<(HTMLButtonElement | null)[]>([]);

  // Start the current tab again from its first letter (or show it finished, with reduced motion).
  const draw = useCallback(() => {
    const s = st.current, el = typed.current, box = out.current;
    if (!el || !box) return;
    s.hold = 0; s.done = s.still;
    if (s.still) { s.typer = null; el.innerHTML = fullHtml(s.tab, s.phone); return; }
    s.typer = new Typer(el, s.tab, s.phone);
    box.scrollTop = 0;
  }, []);

  // Screen size and reduced motion, followed live.
  useEffect(() => {
    const p = matchMedia(PHONE), r = matchMedia("(prefers-reduced-motion: reduce)");
    const read = () => { setPhone(p.matches); setStill(r.matches); };
    read();
    p.addEventListener("change", read); r.addEventListener("change", read);
    return () => { p.removeEventListener("change", read); r.removeEventListener("change", read); };
  }, []);

  // Type only while the panel is on screen and the browser tab is visible.
  useEffect(() => {
    const el = panel.current;
    if (!el) return;
    let inView = false;
    const update = () => setRunning(inView && document.visibilityState === "visible");
    const io = new IntersectionObserver(([e]) => { inView = e.isIntersecting; update(); });
    io.observe(el);
    document.addEventListener("visibilitychange", update);
    return () => { io.disconnect(); document.removeEventListener("visibilitychange", update); };
  }, []);

  useEffect(draw, [tab, phone, still, restart, draw]);

  useEffect(() => {
    if (!running || still) return;
    const id = window.setInterval(() => {
      const s = st.current, box = out.current;
      if (!s.done && s.typer) {
        s.done = !s.typer.step(PER_TICK);
        // Keep the cursor in view (only measures when the text is taller than the box).
        if (box && box.scrollHeight > box.clientHeight) box.scrollTop = box.scrollHeight;
        return;
      }
      if (held.current.hover || held.current.focus) return;
      if (++s.hold > HOLD_TICKS) { s.hold = 0; setTab(t => (t + 1) % TABS.length); }
    }, TICK_MS);
    return () => window.clearInterval(id);
  }, [running, still, draw]);

  const select = (i: number, focus = false) => {
    setTab(i); setRestart(r => r + 1);
    if (focus) tabs.current[i]?.focus();
  };
  const onKey = (e: KeyboardEvent<HTMLButtonElement>) => {
    const last = TABS.length - 1;
    const to = e.key === "ArrowRight" ? (tab === last ? 0 : tab + 1)
      : e.key === "ArrowLeft" ? (tab === 0 ? last : tab - 1)
      : e.key === "Home" ? 0 : e.key === "End" ? last : -1;
    if (to < 0) return;
    e.preventDefault();
    select(to, true);
  };

  const current = TABS[tab];
  return (
    <div ref={panel} id="demo"
      onPointerEnter={e => { if (e.pointerType === "mouse") held.current.hover = true; }}
      onPointerLeave={() => { held.current.hover = false; }}
      onFocus={e => { held.current.focus = (e.target as HTMLElement).matches(":focus-visible"); }}
      onBlur={e => { if (!e.currentTarget.contains(e.relatedTarget as Node | null)) held.current.focus = false; }}
      className="mt-3.5 flex min-h-[340px] w-[900px] max-w-full flex-1 flex-col overflow-hidden rounded-[22px] bg-term text-left shadow-[var(--shadow),inset_0_0_0_1px_var(--line)] phone:mt-2 phone:min-h-[440px] phone:rounded-[20px]">
      <div className="flex min-h-[54px] flex-none items-center gap-[18px] pr-3.5 pl-5 shadow-[inset_0_-1px_0_var(--line)] phone:flex-wrap phone:gap-2 phone:pt-2.5 phone:pr-2.5 phone:pb-2 phone:pl-2.5">
        <div className="flex gap-[7px] phone:flex-1 phone:pl-1" aria-hidden="true">
          {["#F2B5A2", "#EFD88F", "#A5DCC2"].map(c => <i key={c} className="size-[11px] rounded-full phone:size-2.5" style={{ background: c }} />)}
        </div>
        <div role="tablist" aria-label="Demo: a recorded incident on the Volt Electronics support bot"
          className="flex flex-1 gap-1 font-mono text-[13px] phone:order-3 phone:flex-[0_0_100%] phone:justify-between phone:gap-0 phone:text-[11.5px]">
          {TABS.map((t, i) => (
            <button key={t.id} ref={b => { tabs.current[i] = b; }} type="button" role="tab"
              id={`demo-tab-${t.id}`} aria-controls="demo-out" aria-selected={i === tab} tabIndex={i === tab ? 0 : -1}
              onClick={() => select(i)} onKeyDown={onKey}
              className="h-[34px] rounded-[10px] px-3 whitespace-nowrap text-mut aria-selected:bg-chip aria-selected:font-medium aria-selected:text-ink phone:h-8 phone:px-[5px]">
              {t.label}
            </button>
          ))}
        </div>
        <button type="button" onClick={() => select(tab)} aria-label={`Replay the ${current.label} tab`}
          className="h-[34px] rounded-[10px] px-3 font-mono text-[12.5px] text-mut phone:order-2 phone:h-7 phone:text-[11.5px]">
          replay
        </button>
      </div>
      <div ref={out} id="demo-out" role="tabpanel" aria-labelledby={`demo-tab-${current.id}`} tabIndex={0}
        className="out min-h-0 flex-1 overflow-y-auto px-[26px] py-5 font-mono text-[14px] leading-[1.75] whitespace-pre-wrap phone:px-4 phone:py-3.5 phone:text-[12px]">
        <div ref={typed} aria-hidden="true" />
        <p className="sr-only">{plain(current)}</p>
      </div>
    </div>
  );
}
