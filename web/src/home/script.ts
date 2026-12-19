// What the demo panel types. Every line is what the product prints or shows:
// - install: pip's last line and the SDK's own first-run message (sdk/shiftlens/__init__.py,
//   _register), for a script called support_bot.py. The bot name is "<script> on <computer>";
//   "my-laptop" and /home/you stand in for the visitor's computer name and home folder.
// - prompt change, investigation, slack: the recorded demo incident on the Volt Electronics
//   support bot (incident #9 and investigation #13, 12 nov). Every number is the real one.
//   Plain words around the numbers; dates only, never clock times.
// `phone` is a shorter version of a line for screens up to 700 px (the comparison lines).

/** Colour of a line or a piece of one: c = ink, d = muted, k = accent, ok, bad. */
export type Cls = "c" | "d" | "k" | "ok" | "bad";
export type Seg = readonly [text: string, cls?: Cls];
export interface Line { text: string | readonly Seg[]; cls?: Cls; phone?: string | readonly Seg[] }
export interface Tab { id: string; label: string; lines: readonly Line[] }

const blank: Line = { text: "" };

export const INSTALL_CMD = "pip install shiftlens";

export const TABS: readonly Tab[] = [
  {
    id: "install", label: "install",
    lines: [
      { text: "$ " + INSTALL_CMD, cls: "c" },
      { text: "Successfully installed shiftlens-0.2.0", cls: "d" },
      blank,
      { text: "# support_bot.py: two lines at the top", cls: "d" },
      { text: "import shiftlens", cls: "k" },
      { text: "shiftlens.auto()", cls: "k" },
      blank,
      { text: "$ python support_bot.py", cls: "c" },
      { text: "ShiftLens: registered bot 'support_bot on my-laptop'. Dashboard: https://shiftlens.pages.dev/app/ (sign in with the key saved in /home/you/.shiftlens/config.json).", cls: "d" },
      blank,
      { text: [["learning  ", "ok"], ["Nothing is flagged yet (needs 30 answers).", "c"]] },
    ],
  },
  {
    id: "change", label: "prompt change",
    lines: [
      { text: "12 nov   a new prompt went live: prompt_version v1 to v2", cls: "d",
        phone: "12 nov   new prompt: v1 to v2" },
      { text: "comparing the first 10 answers on v2 with the earlier ones", cls: "c",
        phone: "comparing the first 10 answers on v2" },
      { text: "●●●●●●●●●●  10 / 10", cls: "bad" },
      blank,
      { text: [["no longer match the old answers   ", "c"], ["0.87", "bad"], ["   normal is 0.95 or more", "d"]],
        phone: [["no longer match the old answers: ", "c"], ["0.87", "bad"], [" (normal 0.95 or more)", "d"]] },
      { text: [["too alike to each other           ", "c"], ["0.79", "bad"], ["   normal is 0.60 or less", "d"]],
        phone: [["too alike: ", "c"], ["0.79", "bad"], [" (normal 0.60 or less)", "d"]] },
      { text: [["longer answers (median)           ", "c"], ["206 to 313", "bad"], ["   characters", "d"]],
        phone: [["longer: ", "c"], ["206 to 313", "bad"], [" characters (median)", "d"]] },
      blank,
      { text: "Incident #9 opened (SEV2): Volt Electronics support bot", cls: "bad" },
      { text: "new version answers differently", cls: "c" },
      { text: "likely cause: prompt change   confidence 0.90", cls: "k",
        phone: "cause: prompt change, confidence 0.90" },
    ],
  },
  {
    id: "note", label: "investigation",
    lines: [
      { text: "Investigation #13, Volt Electronics support bot, 12 nov", cls: "d",
        phone: "Investigation #13, 12 nov" },
      { text: [["likely cause  ", "d"], ["prompt change", "c"], ["   confidence  ", "d"], ["0.90 (high)", "c"]],
        phone: [["cause  ", "d"], ["prompt change", "c"], ["  confidence  ", "d"], ["0.90", "c"]] },
      blank,
      { text: "Prompt version v2 adds unwanted promotional content to answers", cls: "k" },
      blank,
      { text: [["• ", "d"], ["All answers generated after prompt_version switched to v2 contain a repeated Winter Sale promotion, which was absent in the baseline v1 responses.", "c"]] },
      { text: [["• ", "d"], ["The first 10 answers on v2 are statistically less similar to earlier answers (group similarity 0.87 vs baseline 0.95) indicating a content shift.", "c"]] },
      { text: [["• ", "d"], ["Answers on v2 are significantly longer (median 313 chars vs 206 before), consistent with the added promotional block.", "c"]] },
      blank,
      { text: [["example answers  ", "d"], ["volt-v2-000  volt-v2-001  volt-demo-2990789", "k"]] },
    ],
  },
  {
    id: "slack", label: "slack",
    lines: [
      { text: [["ShiftLens", "c"], ["  app, 12 nov", "d"]] },
      { text: "Incident #9 opened (SEV2): Volt Electronics support bot", cls: "bad" },
      { text: "- new version answers differently", cls: "c" },
      blank,
      { text: "Investigation #13: Volt Electronics support bot", cls: "c" },
      { text: [["Likely cause: ", "d"], ["prompt change", "c"], ["  |  confidence: ", "d"], ["0.90 (high)", "c"]] },
      { text: "Prompt version v2 adds unwanted promotional content to answers", cls: "k" },
      { text: [["Example requests: ", "d"], ["volt-v2-000, volt-v2-001, volt-demo-2990789", "c"]] },
      { text: [["Suggested check: ", "d"], ["Review the prompt template for version v2 to see if a promotional block was inserted; compare it with the v1 template and remove or conditionally disable the block.", "c"]] },
    ],
  },
];

/** A line's segments, for the phone or the laptop version. */
export function segs(line: Line, phone: boolean): readonly Seg[] {
  const t = phone && line.phone !== undefined ? line.phone : line.text;
  return typeof t === "string" ? [[t, line.cls]] : t;
}

export const lineLength = (s: readonly Seg[]) => s.reduce((a, x) => a + x[0].length, 0);

/** The whole tab as plain text, for screen readers. */
export const plain = (t: Tab) =>
  t.lines.map(l => segs(l, false).map(s => s[0]).join("")).filter(Boolean).join("\n");
