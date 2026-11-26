import { defineConfig } from "@playwright/test";

// PW_PORT lets parallel worktrees avoid reusing each other's dev server.
const port = Number(process.env.PW_PORT ?? 5173);

export default defineConfig({
  testDir: "./e2e",
  use: { baseURL: `http://localhost:${port}` },
  webServer: {
    command: `pnpm dev --port ${port} --strictPort`,
    url: `http://localhost:${port}`,
    reuseExistingServer: true,
  },
});
