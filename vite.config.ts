import { resolve } from "node:path";
import { defineConfig } from "vite";

// The frontend lives in ui/ with two entry pages: the overlay pill and the
// settings window. Tauri consumes ui/dist (frontendDist in tauri.conf.json).
export default defineConfig({
  root: "ui",
  clearScreen: false,
  server: { port: 1420, strictPort: true },
  build: {
    target: "chrome110",
    outDir: "dist",
    emptyOutDir: true,
    rollupOptions: {
      input: {
        overlay: resolve(__dirname, "ui/overlay.html"),
        settings: resolve(__dirname, "ui/settings.html"),
      },
    },
  },
});
