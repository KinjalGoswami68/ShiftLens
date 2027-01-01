import { useEffect, useRef } from "react";
import { CORE, CORE_HOME, H, HOMES, ITEMS, W, lineClass, linePath, sayList, type HubItem, type Pos } from "./hubData";

// "Works with what you already use": wide screens (1100 px and up) get the interactive 1440 x 780
// diagram, scaled to the section's width by CSS (hub.css); narrower screens get the same tiles
// stacked. Both are decoration: screen readers get the plain list at the end. Drag, hover and
// the eye are plain DOM updates in one effect, so moving a tile never re-renders React.

const TITLE = "Works with what you already use";
const SUB = "Add two lines to your bot. Alerts go where your team already is.";
const LEGEND = "Solid lines work today, dashed ones are planned.";
const LEFT = ITEMS.filter(i => i.side === "L"), RIGHT = ITEMS.filter(i => i.side === "R");

function Icon({ d }: { d: string }) {
  return (
    <span className="ico">
      <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d={d} />
      </svg>
    </span>
  );
}

function TileBody({ it }: { it: HubItem }) {
  return (
    <>
      <Icon d={it.icon} />
      <span className="lab">{it.label}</span>
      {!it.live && <span className="tag">planned</span>}
    </>
  );
}

function EyeMark({ size }: { size: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" aria-hidden="true">
      <g className="hub-blink">
        <path d="M2 12C5.5 5.6 18.5 5.6 22 12C18.5 18.4 5.5 18.4 2 12Z" fill="var(--bg)" stroke="currentColor" strokeWidth="1.6" strokeLinejoin="round" />
        <g data-iris="">
          <circle cx="12" cy="12" r="4" fill="var(--in)" />
          <circle cx="12" cy="12" r="1.8" fill="var(--ink)" />
          <circle cx="10.7" cy="10.7" r=".85" fill="var(--bg)" />
        </g>
      </g>
    </svg>
  );
}

function Line({ cls, d, id }: { cls: string; d: string; id?: string }) {
  return (
    <g className={cls} data-line={id}>
      <path className="base" d={d} />
      <path className="glow" d={d} />
      <path className="pulse" d={d} pathLength={100} />
    </g>
  );
}

function Blobs() {
  return (
    <>
      <div className="hub-dots" />
      <div className="hub-blob" style={{ width: 420, height: 420, left: -140, bottom: -160, background: "var(--glow1)" }} />
      <div className="hub-blob" style={{ width: 460, height: 460, right: -150, top: -170, background: "var(--glow2)" }} />
      <div className="hub-blob" style={{ width: 300, height: 300, right: 60, bottom: -150, background: "var(--glow1)" }} />
      <div className="hub-blob" style={{ width: 280, height: 280, left: 120, top: -150, background: "var(--glow2)" }} />
    </>
  );
}

/** The wide diagram, exactly the reference layout on a 1440 x 780 canvas. */
function Diagram() {
  return (
    <div className="hub-fit">
      <div className="hub hub-canvas" data-canvas="">
        <div aria-hidden="true"><Blobs /><div className="hub-spot" style={{ left: 340, top: 30 }} /></div>
        <div className="hub-title">
          <h2 className="hub-h">{TITLE}</h2>
          <p className="hub-sub">{SUB}</p>
        </div>
        <div aria-hidden="true">
          <div className="hub-cap" style={{ left: 130, top: 148 }}>PLUGS INTO</div>
          <div className="hub-cap" style={{ left: 1070, top: 253 }}>ALERTS GO TO</div>
          <svg className="hub-lines" width={W} height={H} viewBox={`0 0 ${W} ${H}`}>
            {ITEMS.map(it => <Line key={it.id} id={it.id} cls={lineClass(it, null)} d={linePath(it, HOMES[it.id], CORE_HOME)} />)}
          </svg>
          {ITEMS.map((it, idx) => (
            <div key={it.id} data-tile={it.id} className={`nd ${it.side}${it.live ? " live" : " plan"}`}
              style={{ left: HOMES[it.id].x, top: HOMES[it.id].y, width: HOMES[it.id].w, animationDelay: `${0.05 * idx}s` }}>
              <TileBody it={it} />
            </div>
          ))}
          <div className="core" data-core="" style={{ left: CORE_HOME.x, top: CORE_HOME.y }}>
            <EyeMark size={96} />
            <b>ShiftLens</b>
          </div>
          <div className="hub-legend">Drag any tile. {LEGEND}</div>
        </div>
        <button type="button" className="hub-reset" data-reset="" aria-label="Reset the diagram">Reset</button>
      </div>
    </div>
  );
}

/** Narrow screens: no canvas, no dragging. Inputs, the ShiftLens tile, then outputs. */
function Stacked() {
  const tiles = (items: HubItem[]) => (
    <div className="hs-grid">
      {items.map((it, idx) => (
        <div key={it.id} className={`nd st ${it.side}${it.live ? " live" : " plan"}`} style={{ animationDelay: `${0.05 * idx}s` }}>
          <TileBody it={it} />
        </div>
      ))}
    </div>
  );
  const link = (side: "L" | "R") => (
    <svg className="hs-link" width="24" height="44" viewBox="0 0 24 44">
      <Line cls={`ln ${side} live`} d="M12,2 L12,42" />
    </svg>
  );
  return (
    <div className="hub hub-stack">
      <div aria-hidden="true"><Blobs /></div>
      <div className="hs-in">
        <h2 className="hs-h">{TITLE}</h2>
        <p className="hs-sub">{SUB}</p>
        <div aria-hidden="true" className="hs-body">
          <div className="hub-cap hs-cap">PLUGS INTO</div>
          {tiles(LEFT)}
          {link("L")}
          <div className="core st"><EyeMark size={64} /><b>ShiftLens</b></div>
          {link("R")}
          <div className="hub-cap hs-cap">ALERTS GO TO</div>
          {tiles(RIGHT)}
          <p className="hs-legend">{LEGEND}</p>
        </div>
      </div>
    </div>
  );
}

/** The same information as plain text for screen readers. */
function ReaderList() {
  const now = LEFT.filter(i => i.live), planned = LEFT.filter(i => !i.live);
  return (
    <ul className="sr-only">
      <li>Plugs into today: {sayList(now)}.</li>
      {planned.length > 0 && <li>Planned, not available yet: {sayList(planned)}.</li>}
      <li>Alerts go to: {sayList(RIGHT.filter(i => i.live))}.</li>
    </ul>
  );
}

/** Drag, hover highlight, the eye, Reset, and pausing the animations off screen. */
function useHub(ref: React.RefObject<HTMLElement | null>) {
  useEffect(() => {
    const sec = ref.current;
    const hub = sec?.querySelector<HTMLElement>("[data-canvas]");
    if (!sec || !hub) return;
    const tile = new Map<string, HTMLElement>(), line = new Map<string, SVGGElement>();
    hub.querySelectorAll<HTMLElement>("[data-tile]").forEach(el => tile.set(el.dataset.tile!, el));
    hub.querySelectorAll<SVGGElement>("[data-line]").forEach(el => line.set(el.dataset.line!, el));
    const coreEl = hub.querySelector<HTMLElement>("[data-core]")!;
    const irisEl = hub.querySelector<SVGGElement>("[data-iris]")!;
    const reset = hub.querySelector<HTMLButtonElement>("[data-reset]")!;
    const still = window.matchMedia("(prefers-reduced-motion: reduce)");

    const pos: Record<string, Pos> = { core: { ...CORE_HOME } };
    for (const it of ITEMS) pos[it.id] = { x: HOMES[it.id].x, y: HOMES[it.id].y };
    let drag: { id: string; sx: number; sy: number; ox: number; oy: number } | null = null;
    let front = 0, hot: string | null = null, lastX: number | null = null, lastY: number | null = null;
    const scale = () => hub.getBoundingClientRect().width / W || 1;   // the canvas is scaled to fit

    function draw(px?: number, py?: number) {
      if (px != null && py != null) { lastX = px; lastY = py; }
      const c = pos.core;
      coreEl.style.left = c.x + "px"; coreEl.style.top = c.y + "px";
      for (const it of ITEMS) {
        const p = pos[it.id], el = tile.get(it.id)!, g = line.get(it.id)!;
        el.style.left = p.x + "px"; el.style.top = p.y + "px"; el.classList.toggle("hot", hot === it.id);
        g.setAttribute("class", lineClass(it, hot));
        const d = linePath(it, p, c);
        for (const path of Array.from(g.children)) path.setAttribute("d", d);
      }
      if (still.matches) { irisEl.removeAttribute("transform"); return; }
      // the pupil follows the cursor
      const mx = lastX == null ? c.x + 92 : lastX, my = lastY == null ? c.y + 70 : lastY, ax = mx - (c.x + 92), ay = my - (c.y + 70);
      const len = Math.sqrt(ax * ax + ay * ay) || 1, k = Math.min(1, len / 260);
      irisEl.setAttribute("transform", `translate(${(ax / len * 2.6 * k).toFixed(2)} ${(ay / len * 1.5 * k).toFixed(2)})`);
    }

    const off: Array<() => void> = [];
    const on = <K extends keyof HTMLElementEventMap>(el: HTMLElement, type: K, fn: (e: HTMLElementEventMap[K]) => void) => {
      el.addEventListener(type, fn as EventListener);
      off.push(() => el.removeEventListener(type, fn as EventListener));
    };
    const start = (e: PointerEvent, id: string, el: HTMLElement) => {
      if (e.pointerType === "touch") return;          // no dragging on touch: the page keeps scrolling
      e.preventDefault();
      drag = { id, sx: e.clientX, sy: e.clientY, ox: pos[id].x, oy: pos[id].y };
      el.style.zIndex = String(++front);               // the tile being moved stays on top of the others
      try { el.setPointerCapture(e.pointerId); } catch { /* not capturable */ }
    };
    for (const it of ITEMS) {
      const el = tile.get(it.id)!;
      on(el, "pointerdown", e => start(e, it.id, el));
      on(el, "pointerenter", e => { if (!drag && e.pointerType !== "touch") { hot = it.id; draw(); } });
      on(el, "pointerleave", e => { if (!drag && e.pointerType !== "touch") { hot = null; draw(); } });
    }
    on(coreEl, "pointerdown", e => start(e, "core", coreEl));
    on(hub, "pointermove", e => {
      if (e.pointerType === "touch") return;
      const r = hub.getBoundingClientRect(), s = scale(), px = (e.clientX - r.left) / s, py = (e.clientY - r.top) / s;
      if (drag) {
        const w = drag.id === "core" ? CORE : 250, h = drag.id === "core" ? CORE : 56;
        pos[drag.id] = {
          x: Math.max(8, Math.min(W - w - 8, drag.ox + (e.clientX - drag.sx) / s)),
          y: Math.max(130, Math.min(H - h - 60, drag.oy + (e.clientY - drag.sy) / s)),
        };
        hot = drag.id === "core" ? null : drag.id;
      }
      draw(px, py);
    });
    const stop = () => { if (drag) { drag = null; hot = null; draw(); } };
    on(hub, "pointerup", stop);
    on(hub, "pointercancel", stop);
    on(reset, "click", () => {
      for (const it of ITEMS) pos[it.id] = { x: HOMES[it.id].x, y: HOMES[it.id].y };
      pos.core = { ...CORE_HOME }; hot = null; front = 0;
      [coreEl, ...tile.values()].forEach(el => { el.style.zIndex = ""; });
      draw();
    });

    // Pop in the first time the section is seen; pause the pulses off screen and in a hidden tab.
    let visible = false;
    const sync = () => sec.toggleAttribute("data-paused", !visible || document.hidden);
    sec.setAttribute("data-armed", "");
    const io = new IntersectionObserver(entries => {
      visible = entries.some(e => e.isIntersecting);
      if (visible) sec.setAttribute("data-seen", "");
      sync();
    });
    io.observe(sec);
    document.addEventListener("visibilitychange", sync);
    off.push(() => document.removeEventListener("visibilitychange", sync));
    draw();
    return () => { io.disconnect(); off.forEach(f => f()); };
  }, [ref]);
}

export function Hub() {
  const ref = useRef<HTMLElement>(null);
  useHub(ref);
  return (
    <section id="works-with" ref={ref} className="hub-sec">
      <Diagram />
      <Stacked />
      <ReaderList />
    </section>
  );
}
