import { useEffect, useState } from "react";

// Hash routes, so deep links work on GitHub Pages (no server-side rewrites):
//   #/                incidents     #/incidents/12   incident detail
//   #/health          bot health    #/setup          register + first answer
//   #/runs            agent runs    #/runs/7         one run, step by step
//   #/try             try without code (no key needed)
//   #/admin           owner admin page (ADMIN_TOKEN; not in the nav)
//   #/account         sign in with GitHub, your bots (phase 18)
export type Route =
  | { name: "incidents" }
  | { name: "incident"; id: string }
  | { name: "runs" }
  | { name: "run"; id: string }
  | { name: "health" }
  | { name: "setup" }
  | { name: "try" }
  | { name: "admin" }
  | { name: "account" };

export function parse(hash: string): Route {
  const p = hash.replace(/^#/, "").replace(/\/+$/, "") || "/";
  const m = p.match(/^\/incidents\/(\d+)$/);
  if (m) return { name: "incident", id: m[1] };
  const r = p.match(/^\/runs\/(\d+)$/);
  if (r) return { name: "run", id: r[1] };
  if (p === "/runs") return { name: "runs" };
  if (p === "/health") return { name: "health" };
  if (p === "/setup") return { name: "setup" };
  if (p === "/try") return { name: "try" };
  if (p === "/admin") return { name: "admin" };
  if (p === "/account") return { name: "account" };
  return { name: "incidents" };
}

export const href = (r: Route): string =>
  r.name === "incident" ? `#/incidents/${r.id}` : r.name === "run" ? `#/runs/${r.id}`
    : r.name === "incidents" ? "#/" : `#/${r.name}`;

export function useRoute(): Route {
  const [route, setRoute] = useState(() => parse(window.location.hash));
  useEffect(() => {
    const on = () => { setRoute(parse(window.location.hash)); window.scrollTo(0, 0); };
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return route;
}
