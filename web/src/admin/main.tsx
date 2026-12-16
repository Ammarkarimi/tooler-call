import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "@shared/theme.css";
import { useAuthMode } from "@shared/api";

useAuthMode("admin");

// Placeholder: replaced by the admin app.
createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <p>Tooler admin app</p>
  </StrictMode>,
);
