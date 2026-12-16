import { resolve } from "node:path";
import { defineConfig, type Plugin } from "vite";
import react from "@vitejs/plugin-react";

// Two single-page apps share one build: the user app at "/" and the admin app at "/admin/".
// In dev, deep links under /admin (e.g. /admin/runs) must load admin/index.html.
function adminSpaFallback(): Plugin {
  return {
    name: "admin-spa-fallback",
    configureServer(server) {
      server.middlewares.use((req, _res, next) => {
        if (req.url && /^\/admin(\/[^.?]*)?(\?.*)?$/.test(req.url)) {
          req.url = "/admin/index.html";
        }
        next();
      });
    },
  };
}

export default defineConfig({
  plugins: [react(), adminSpaFallback()],
  resolve: { alias: { "@shared": resolve(import.meta.dirname, "src/shared") } },
  build: {
    outDir: resolve(import.meta.dirname, "../tooler/server/static"),
    emptyOutDir: true,
    rollupOptions: {
      input: {
        app: resolve(import.meta.dirname, "index.html"),
        admin: resolve(import.meta.dirname, "admin/index.html"),
      },
    },
  },
  server: {
    port: 5173,
    // Override with TOOLER_API=http://127.0.0.1:8100 npm run dev -- --port 5180
    proxy: { "/api": { target: process.env.TOOLER_API ?? "http://127.0.0.1:8000" } },
  },
});
