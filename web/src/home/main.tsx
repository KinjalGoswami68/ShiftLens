import { StrictMode } from "react";
import { createRoot, hydrateRoot } from "react-dom/client";
import "./home.css";
import "./hub.css";
import { Home } from "./Home";

const root = document.getElementById("home")!;
const app = <StrictMode><Home /></StrictMode>;
// The build puts the rendered page in #home (vite.config.ts); attach to it. A dev server
// without it renders from scratch.
if (root.firstElementChild) hydrateRoot(root, app); else createRoot(root).render(app);
