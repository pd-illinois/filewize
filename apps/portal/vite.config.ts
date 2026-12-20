import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";

export default defineConfig({
  server: { headers: { "Cache-Control": "no-store" } },
  preview: { headers: { "Cache-Control": "no-store" } },
  build: {
    rolldownOptions: {
      input: {
        main: fileURLToPath(new URL("./index.html", import.meta.url)),
        callback: fileURLToPath(new URL("./auth/callback.html", import.meta.url)),
      },
    },
  },
});
