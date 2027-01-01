// The "Works with what you already use" hub. One list drives the wide diagram, the stacked
// phone layout and the screen-reader list. live: true = released on PyPI and tested (solid,
// glowing line); live: false = planned (dashed, quiet). Flip a flag only in the deploy that
// follows the release (Anthropic: after shiftlens 0.4.0 is on PyPI).

export const W = 1440, H = 780, CORE = 184;
export const CORE_HOME = { x: 628, y: 318 };

const I = {
  bubble: "M4 5h16v11H9l-5 4z", bolt: "M13 2L5 14h6l-1 8 8-12h-6z", code: "M8 7l-5 5 5 5M16 7l5 5-5 5",
  doc: "M6 3h9l4 4v14H6zM9 11h7M9 15h7",
  link: "M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1",
  bot: "M7 9h10v9H7zM12 9V5M9.5 13h.01M14.5 13h.01M4 13v3M20 13v3", pulse: "M3 12h4l3-7 4 14 3-7h4",
  msg: "M4 12a8 8 0 1 1 3.5 6.6L4 20l1-3.6A8 8 0 0 1 4 12z", hash: "M9 4L7 20M17 4l-2 16M4 9h16M3 15h16",
  hook: "M8 3v10a4 4 0 0 0 8 0v-2M13 8l3 3 3-3", term: "M4 5h16v14H4zM8 10l3 2-3 2M13 15h3",
};

export type Side = "L" | "R";
export type HubItem = { id: string; label: string; live: boolean; icon: string; side: Side };

export const ITEMS: HubItem[] = [
  { id: "openai", label: "OpenAI", live: true, icon: I.bubble, side: "L" },
  { id: "groq", label: "Groq", live: true, icon: I.bolt, side: "L" },
  { id: "http", label: "Any HTTP client", live: true, icon: I.code, side: "L" },
  { id: "anthropic", label: "Anthropic", live: false, icon: I.doc, side: "L" },
  { id: "langchain", label: "LangChain", live: false, icon: I.link, side: "L" },
  { id: "agents", label: "OpenAI Agents", live: false, icon: I.bot, side: "L" },
  { id: "otel", label: "OpenTelemetry", live: false, icon: I.pulse, side: "L" },
  { id: "discord", label: "Discord", live: true, icon: I.msg, side: "R" },
  { id: "slack", label: "Slack", live: true, icon: I.hash, side: "R" },
  { id: "webhook", label: "Webhook", live: true, icon: I.hook, side: "R" },
  { id: "terminal", label: "Terminal", live: true, icon: I.term, side: "R" },
];

export type Pos = { x: number; y: number };
export type Home = Pos & { w: number };

/** Where each tile starts on the 1440 x 780 canvas (and goes back to on Reset). */
export const HOMES: Record<string, Home> = (() => {
  const out: Record<string, Home> = {};
  let nL = 0, nR = 0;
  for (const it of ITEMS) {
    out[it.id] = it.side === "L" ? { x: 130, y: 172 + nL++ * 70, w: 250 } : { x: 1070, y: 277 + nR++ * 70, w: 240 };
  }
  return out;
})();

/** The curve from a left tile into the core, or from the core out to a right tile. */
export function linePath(it: HubItem, p: Pos, c: Pos): string {
  const w = HOMES[it.id].w;
  let x1, y1, x2, y2;
  if (it.side === "L") { x1 = p.x + w; y1 = p.y + 28; x2 = c.x; y2 = c.y + 92; } else { x1 = c.x + 184; y1 = c.y + 92; x2 = p.x; y2 = p.y + 28; }
  const dx = Math.max(70, Math.abs(x2 - x1) * 0.5);
  return `M${x1},${y1} C${x1 + dx},${y1} ${x2 - dx},${y2} ${x2},${y2}`;
}

export const lineClass = (it: HubItem, hot: string | null) =>
  `ln ${it.side}${it.live ? " live" : " plan"}${hot === it.id ? " hot" : hot ? " dim" : ""}`;

/** "OpenAI, Groq and Any HTTP client" for the screen-reader list. */
export function sayList(items: HubItem[]): string {
  const names = items.map(i => i.label);
  return names.length < 2 ? names.join("") : `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}
