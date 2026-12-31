import { LOCAL_MODE_URL, REPO_URL, SCORECARD_URL } from "../config";

// Relative to the landing page, so the same build works at / (Cloudflare) and /ShiftLens/ (GitHub Pages).
export const LINKS = {
  demo: "app/demo/",
  signIn: "app/#/account",
  scorecard: SCORECARD_URL,
  localMode: LOCAL_MODE_URL,
  github: REPO_URL,
};

export const THEME_KEY = "shiftlens.home.theme";
