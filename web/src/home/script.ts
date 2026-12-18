// What the demo panel types. Every string is what the product prints or shows, from the recorded
// demo incident (Volt Electronics support bot, incident #9 on 12 nov, investigation #13), the SDK's
// own messages and the app's bot-health texts. Plain words are added around the numbers; every
// number is the real one. Dates only, never clock times.
//
// A line is a list of segments [text, class?]. Classes: c = command, k = key text, m = muted,
// ok = state ready, bad = incident, a = accent, cite = a cited evidence chip.
export type Seg = [string, string?];
export interface Line {
  segs: Seg[];
  /** characters per second; 0 = the line appears at once */
  cps?: number;
  /** pause before the line starts, ms */
  wait?: number;
  /** bullet in front of the line */
  dot?: "ok" | "bad" | "a" | "m";
  /** prompt sign in front ($ or >>>) */
  prompt?: string;
  /** extra space above */
  gap?: boolean;
}
export interface Tab { id: string; label: string; lines: Line[] }

const CMD = 34, OUT = 150, NOTE = 95;

export const INSTALL_CMD = 'pip install "git+https://github.com/KinjalGoswami68/ShiftLens.git#subdirectory=sdk"';

export const TABS: Tab[] = [
  {
    id: "install", label: "install",
    lines: [
      { prompt: "$", segs: [[INSTALL_CMD, "c"]], cps: 60 },
      { segs: [["Successfully installed shiftlens-0.2.0", "m"]], cps: 0, wait: 500 },
      { gap: true, segs: [["# add two lines to your bot", "m"]], cps: OUT, wait: 500 },
      { prompt: ">>>", segs: [["import shiftlens", "c"]], cps: CMD },
      { prompt: ">>>", segs: [["shiftlens.auto()", "c"]], cps: CMD, wait: 200 },
      { segs: [["ShiftLens: registered bot 'support_bot on laptop'. Dashboard: https://shiftlens.pages.dev/app/ (sign in with the key saved in /home/you/.shiftlens/config.json).", "m"]], cps: OUT, wait: 700 },
      { gap: true, dot: "m", segs: [["learning  ", "k"], ["Collecting answers to learn what normal looks like. Nothing is flagged yet (needs 30 answers).", "m"]], cps: OUT, wait: 900 },
      { dot: "a", segs: [["provisional  ", "k"], ["Answers are flagged on this dashboard, but no Slack alerts or investigations yet, until the threshold is stable and traffic spans 2 hours.", "m"]], cps: OUT, wait: 900 },
      { dot: "ok", segs: [["ready  ", "ok"], ["Detection is on: incidents open, investigations run and Slack messages are sent.", "k"]], cps: OUT, wait: 900 },
    ],
  },
  {
    id: "change", label: "prompt change",
    lines: [
      { segs: [["Volt Electronics support bot", "k"], ["  ·  ", "m"], ["ready", "ok"]], cps: 0 },
      { gap: true, segs: [["12 nov  ", "m"], ["a new prompt went live: prompt_version changed to 'v2' (before: v1)", "k"]], cps: OUT, wait: 400 },
      { segs: [["comparing the first 10 answers on v2 with the earlier ones", "m"]], cps: OUT, wait: 300 },
      { gap: true, dot: "bad", segs: [["new answers no longer match the old ones ", "k"], ["(0.87, normal is 0.95 or more)", "m"]], cps: OUT, wait: 900 },
      { dot: "bad", segs: [["new answers all look alike, as if a fixed text was added ", "k"], ["(0.79, normal is 0.60 or less)", "m"]], cps: OUT, wait: 600 },
      { dot: "bad", segs: [["answers got longer ", "k"], ["(median 206 to 313 characters)", "m"]], cps: OUT, wait: 600 },
      { gap: true, segs: [["Incident #9 opened (SEV2): Volt Electronics support bot", "bad"]], cps: OUT, wait: 900 },
      { segs: [["- new version answers differently", "m"]], cps: OUT },
      { segs: [["likely cause: ", "m"], ["prompt change", "k"], ["  ·  confidence ", "m"], ["0.90", "k"]], cps: OUT, wait: 500 },
    ],
  },
  {
    id: "note", label: "investigation",
    lines: [
      { segs: [["investigation note  ·  written by an LLM (gpt-oss-120b) from the evidence; its confidence is capped by the rules", "m"]], cps: 0 },
      { gap: true, segs: [["prompt_change", "k"], ["  confidence 0.90", "m"]], cps: OUT, wait: 300 },
      { segs: [["Prompt version v2 adds unwanted promotional content to answers", "k"]], cps: NOTE, wait: 300 },
      { gap: true, dot: "a", segs: [["All answers generated after prompt_version switched to v2 contain a repeated Winter Sale promotion, which was absent in the baseline v1 responses. ", ""], ["answers alike 0.79 vs ≤0.60", "cite"], [" ", ""], ["prompt v2", "cite"]], cps: NOTE, wait: 400 },
      { dot: "a", segs: [["The first 10 answers on v2 are statistically less similar to earlier answers (group similarity 0.87 vs baseline 0.95) indicating a content shift. ", ""], ["content shift 0.87 vs ≥0.95", "cite"]], cps: NOTE, wait: 300 },
      { dot: "a", segs: [["Answers on v2 are significantly longer (median 313 chars vs 206 before), consistent with the added promotional block. ", ""], ["median 206 → 313 chars", "cite"], [" ", ""], ["length 1.5×", "cite"]], cps: NOTE, wait: 300 },
      { gap: true, segs: [["example requests  ", "m"], ["volt-v2-000", "cite"], [" ", ""], ["volt-v2-001", "cite"], [" ", ""], ["volt-demo-2990789", "cite"]], cps: OUT, wait: 400 },
    ],
  },
  {
    id: "slack", label: "slack",
    lines: [
      { segs: [["ShiftLens", "k"], ["  app  ·  12 nov", "m"]], cps: 0 },
      { gap: true, segs: [["Incident #9 opened (SEV2): Volt Electronics support bot", "k"]], cps: OUT, wait: 500 },
      { segs: [["- new version answers differently", ""]], cps: OUT },
      { gap: true, segs: [["Investigation #13: Volt Electronics support bot", "k"]], cps: OUT, wait: 300 },
      { segs: [["Likely cause: ", "k"], ["prompt change  |  ", ""], ["confidence: ", "k"], ["0.90 (high)", ""]], cps: OUT },
      { segs: [["Prompt version v2 adds unwanted promotional content to answers", ""]], cps: OUT },
      { gap: true, segs: [["- All answers generated after prompt_version switched to v2 contain a repeated Winter Sale promotion, which was absent in the baseline v1 responses. ", ""], ["(R2, V1)", "m"]], cps: OUT },
      { segs: [["- The first 10 answers on v2 are statistically less similar to earlier answers (group similarity 0.87 vs baseline 0.95) indicating a content shift. ", ""], ["(R1)", "m"]], cps: OUT },
      { segs: [["- Answers on v2 are significantly longer (median 313 chars vs 206 before), consistent with the added promotional block. ", ""], ["(R3, S1)", "m"]], cps: OUT },
      { gap: true, segs: [["Example requests: ", "k"], ["volt-v2-000", "cite"], [", ", ""], ["volt-v2-001", "cite"], [", ", ""], ["volt-demo-2990789", "cite"]], cps: OUT },
      { segs: [["Suggested check: ", "k"], ["Review the prompt template for version v2 to see if a promotional block was inserted; compare it with the v1 template and remove or conditionally disable the block.", ""]], cps: OUT },
    ],
  },
];

/** The whole tab as plain text, for screen readers and for reduced motion. */
export const plain = (t: Tab) => t.lines.map(l => (l.prompt ? l.prompt + " " : "") + l.segs.map(s => s[0]).join("")).join("\n");
