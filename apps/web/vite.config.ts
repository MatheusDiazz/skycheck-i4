/// <reference types="vitest/config" />
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The API base is always the relative "/api". In dev, proxy to uvicorn;
// in production, Firebase Hosting rewrites /api/** on the same origin.
export default defineConfig({
  plugins: [react()],
  server: {
    // SKYCHECK_API_PROXY lets a second checkout talk to its own API (e.g. http://localhost:8010).
    proxy: { "/api": process.env.SKYCHECK_API_PROXY ?? "http://localhost:8000" },
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
    include: ["src/**/*.test.{ts,tsx}"],
  },
});
