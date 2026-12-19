import { useEffect, useRef, useState } from "react";
import { Eye } from "./Eye";
import { LINKS, THEME_KEY } from "./links";

type Theme = "light" | "dark";
const THEME_COLOR: Record<Theme, string> = { light: "#FFF9E6", dark: "#1E1A21" };

/** Round button: switches light/dark, remembers it. The saved choice is applied before the
 *  first paint by the inline script in index.html; this only follows it. */
function ThemeToggle() {
  const [theme, setTheme] = useState<Theme>("light");
  useEffect(() => { setTheme(document.documentElement.dataset.theme === "dark" ? "dark" : "light"); }, []);
  const next: Theme = theme === "dark" ? "light" : "dark";
  const flip = () => {
    document.documentElement.dataset.theme = next;
    document.querySelector('meta[name="theme-color"]')?.setAttribute("content", THEME_COLOR[next]);
    document.querySelector('meta[name="color-scheme"]')?.setAttribute("content", `only ${next}`);
    try { localStorage.setItem(THEME_KEY, next); } catch { /* private mode: not remembered */ }
    setTheme(next);
  };
  return (
    <button type="button" onClick={flip} aria-label={`Switch to ${next} theme`}
      className="flex size-11 items-center justify-center rounded-full bg-chip text-ink">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" aria-hidden="true">
        <circle cx="12" cy="12" r="9" stroke="currentColor" strokeWidth="2" />
        <path d="M12 3a9 9 0 0 1 0 18z" fill="currentColor" />
      </svg>
    </button>
  );
}

const NAV = [
  { href: LINKS.demo, label: "Live demo" },
  { href: "#scorecard", label: "Scorecard" },
  { href: LINKS.github, label: "GitHub" },
];

/** Phone only: the three links in a small menu. */
function PhoneMenu() {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  const btn = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!open) return;
    const close = (e: Event) => {
      if (e instanceof KeyboardEvent) { if (e.key === "Escape") { setOpen(false); btn.current?.focus(); } return; }
      if (!box.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("keydown", close);
    document.addEventListener("pointerdown", close);
    return () => { document.removeEventListener("keydown", close); document.removeEventListener("pointerdown", close); };
  }, [open]);
  return (
    <div ref={box} className="relative hidden phone:block">
      <button ref={btn} type="button" aria-expanded={open} aria-controls="phone-menu" aria-label="Menu"
        onClick={() => setOpen(o => !o)}
        className="flex size-11 items-center justify-center rounded-full text-ink shadow-[inset_0_0_0_1.5px_var(--line)]">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" aria-hidden="true">
          <path d="M4 8h16M4 16h16" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
        </svg>
      </button>
      <nav id="phone-menu" aria-label="Menu" hidden={!open}
        className="absolute right-0 top-[52px] z-10 flex min-w-[180px] flex-col rounded-[16px] bg-card p-1.5 text-[15px] shadow-[var(--shadow),inset_0_0_0_1px_var(--line)]">
        {NAV.map(l => (
          <a key={l.label} href={l.href} onClick={() => setOpen(false)}
            className="flex h-11 items-center rounded-[10px] px-3.5 hover:bg-chip">{l.label}</a>
        ))}
      </nav>
    </div>
  );
}

export function Header() {
  return (
    <header className="relative z-10 flex h-20 flex-none items-center justify-between px-[72px] phone:h-16 phone:px-5">
      <a href="./" aria-label="ShiftLens home"
        className="flex items-center gap-2.5 font-disp text-[20px] font-semibold tracking-[-.02em] phone:gap-2 phone:text-[18px]">
        <Eye className="phone:size-[30px]" />
        ShiftLens
      </a>
      <nav aria-label="Main" className="flex items-center gap-[30px] text-[15px] text-ink phone:gap-2">
        {NAV.map(l => <a key={l.label} href={l.href} className="phone:hidden">{l.label}</a>)}
        <PhoneMenu />
        <ThemeToggle />
        <a href={LINKS.signIn}
          className="flex h-11 items-center rounded-full px-5 font-medium text-ink shadow-[inset_0_0_0_1.5px_var(--ink)] phone:px-4 phone:text-[14.5px]">
          Sign in
        </a>
      </nav>
    </header>
  );
}
