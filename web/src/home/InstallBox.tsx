import { useEffect, useRef, useState } from "react";
import { INSTALL_CMD } from "./script";

async function copyText(text: string): Promise<boolean> {
  try { await navigator.clipboard.writeText(text); return true; } catch { /* fall through */ }
  // Older browsers, or a page not served over https: copy from a hidden text field.
  const t = document.createElement("textarea");
  t.value = text; t.setAttribute("readonly", ""); t.style.position = "fixed"; t.style.opacity = "0";
  document.body.appendChild(t); t.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch { ok = false; }
  t.remove();
  return ok;
}

/** "$ pip install shiftlens" with a copy button that really copies and says "copied". */
export function InstallBox() {
  const [said, setSaid] = useState<"" | "copied" | "failed">("");
  const timer = useRef<number>(0);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  const copy = async () => {
    setSaid((await copyText(INSTALL_CMD)) ? "copied" : "failed");
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => setSaid(""), 1600);
  };
  return (
    <div className="flex h-[54px] items-center justify-between gap-[18px] rounded-full bg-card pl-5 pr-1.5 font-mono text-[15px] shadow-[inset_0_0_0_1px_var(--line)] phone:h-[52px] phone:gap-2 phone:pl-[18px] phone:text-[14px]">
      <code className="whitespace-nowrap"><span className="text-acc" aria-hidden="true">$ </span>{INSTALL_CMD}</code>
      <button type="button" onClick={copy} aria-label="Copy the install command"
        className="h-11 min-w-[76px] rounded-full bg-chip px-3.5 text-[13px] font-medium text-ink">
        {said === "failed" ? "copy failed" : said || "copy"}
      </button>
      <span className="sr-only" aria-live="polite">{said === "copied" ? "Copied to the clipboard" : said === "failed" ? "Could not copy" : ""}</span>
    </div>
  );
}
