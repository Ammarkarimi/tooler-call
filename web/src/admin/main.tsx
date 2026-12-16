import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "@shared/theme.css";
import "./admin.css";
import { useAuthMode } from "@shared/api";
import { App } from "./App";
import { applyInitialTheme } from "./lib/theme";

// The admin app sends the admin token with every request.
useAuthMode("admin");
applyInitialTheme();

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
