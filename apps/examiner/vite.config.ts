import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";

export default defineConfig({
  publicDir: fileURLToPath(new URL("../portal/public", import.meta.url)),
  server: { headers: { "Cache-Control": "no-store" } },
  preview: { headers: { "Cache-Control": "no-store" } },
  build: {
    rolldownOptions: {
      input: {
        main: fileURLToPath(new URL("./index.html", import.meta.url)),
        callback: fileURLToPath(new URL("./auth/callback.html", import.meta.url)),
        teamsConfig: fileURLToPath(new URL("./teams/config.html", import.meta.url)),
        privacy: fileURLToPath(new URL("./teams/privacy.html", import.meta.url)),
        terms: fileURLToPath(new URL("./teams/terms.html", import.meta.url)),
      },
    },
  },
});
