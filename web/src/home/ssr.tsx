// Build time only: renders the landing page to HTML so the first screen (headline included)
// arrives in the HTML itself, before any script runs. main.tsx then attaches to it.
import { renderToString } from "react-dom/server";
import { Home } from "./Home";

export const render = () => renderToString(<Home />);
