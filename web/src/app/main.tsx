import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "@shared/theme.css";
import "./styles/base.css";
import "./styles/components.css";
import "./styles/composer.css";
import "./styles/run.css";
import "./styles/pages.css";
import { App } from "./App";
import { applyTheme, resolveTheme } from "./lib/theme";

// Apply the theme before the first paint (stored choice, else the OS preference).
applyTheme(resolveTheme());

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
