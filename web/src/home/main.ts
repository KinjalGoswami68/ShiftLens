import "@fontsource/instrument-serif/latin-400.css";
import "@fontsource/instrument-serif/latin-400-italic.css";
import "@fontsource/ibm-plex-sans/latin-400.css";
import "@fontsource/ibm-plex-sans/latin-500.css";
import "@fontsource/jetbrains-mono/latin-400.css";
import "@fontsource/jetbrains-mono/latin-500.css";
import "./home.css";
import { mountDemo } from "./demo";
import { INSTALL_CMD } from "./script";

const html = document.documentElement;
const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
const save = (k: string, v: string) => { try { localStorage.setItem(k, v); } catch { /* private mode */ } };
const read = (k: string) => { try { return localStorage.getItem(k); } catch { return null; } };

// ---- theme: light by default, the visitor's choice is remembered (the head script applies it before paint)
const themeBtn = document.getElementById("theme") as HTMLButtonElement;
const syncTheme = () => {
  const dark = html.dataset.theme === "dark";
  themeBtn.setAttribute("aria-pressed", String(dark));
  themeBtn.setAttribute("aria-label", dark ? "Switch to light theme" : "Switch to dark theme");
  (document.querySelector('meta[name="theme-color"]') as HTMLMetaElement).content = getComputedStyle(html).getPropertyValue("--bg").trim();
};
themeBtn.addEventListener("click", () => {
  html.dataset.theme = html.dataset.theme === "dark" ? "light" : "dark";
  save("shiftlens.home.theme", html.dataset.theme); syncTheme();
});
syncTheme();

// ---- phone menu
const menuBtn = document.getElementById("menu-btn") as HTMLButtonElement;
const menu = document.getElementById("menu") as HTMLElement;
const setMenu = (open: boolean) => { menu.hidden = !open; menuBtn.setAttribute("aria-expanded", String(open)); };
menuBtn.addEventListener("click", () => setMenu(menu.hidden === true));
document.addEventListener("keydown", e => { if (e.key === "Escape" && !menu.hidden) { setMenu(false); menuBtn.focus(); } });
document.addEventListener("click", e => { if (!menu.hidden && !menu.contains(e.target as Node) && e.target !== menuBtn && !menuBtn.contains(e.target as Node)) setMenu(false); });

// ---- copy the install command
const copyBtn = document.getElementById("copy") as HTMLButtonElement;
const copyLabel = copyBtn.querySelector("span")!;
const said = document.getElementById("copy-said")!;
let resetT = 0;
copyBtn.addEventListener("click", async () => {
  let ok = false;
  try { await navigator.clipboard.writeText(INSTALL_CMD); ok = true; } catch {
    // older browsers / no permission: select the text and use the legacy copy command
    const ta = document.createElement("textarea"); ta.value = INSTALL_CMD; ta.setAttribute("readonly", "");
    ta.style.cssText = "position:fixed;opacity:0"; document.body.append(ta); ta.select();
    try { ok = document.execCommand("copy"); } catch { ok = false; }
    ta.remove();
  }
  copyLabel.textContent = ok ? "copied" : "press Ctrl+C";
  said.textContent = ok ? "Install command copied." : "Could not copy. Select the command and copy it.";
  copyBtn.classList.toggle("done", ok);
  clearTimeout(resetT);
  resetT = window.setTimeout(() => { copyLabel.textContent = "copy"; copyBtn.classList.remove("done"); said.textContent = ""; }, 2200);
});

// ---- the demo panel
mountDemo(document.getElementById("demo")!, reduced);

// ---- review switches: only on preview addresses and locally, never on the two live addresses
const live = ["shiftlens.pages.dev", "kinjalgoswami68.github.io"].includes(location.hostname);
if (!live) {
  const box = document.getElementById("review") as HTMLElement;
  box.hidden = false;
  for (const [key, attr] of [["shiftlens.home.palette", "palette"], ["shiftlens.home.panel", "panel"]] as const) {
    const v = read(key); if (v) html.dataset[attr] = v;
    box.querySelectorAll<HTMLButtonElement>(`[data-${attr}]`).forEach(b => {
      const sync = () => box.querySelectorAll<HTMLButtonElement>(`[data-${attr}]`).forEach(x => x.setAttribute("aria-pressed", String(x.dataset[attr] === (html.dataset[attr] ?? (attr === "palette" ? "peach" : "ink")))));
      b.addEventListener("click", () => { html.dataset[attr] = b.dataset[attr]!; save(key, b.dataset[attr]!); sync(); syncTheme(); });
      sync();
    });
  }
}
