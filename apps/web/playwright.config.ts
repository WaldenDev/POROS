import { defineConfig } from "@playwright/test";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

process.env.POROS_SMOKE_DIR ||= mkdtempSync(join(tmpdir(), "poros-smoke-"));
const api = "http://127.0.0.1:8879";

export default defineConfig({
  testDir: "./tests",
  testMatch: "smoke.spec.ts",
  globalTeardown: "./tests/cleanup.ts",
  workers: 1,
  timeout: 30000,
  use: { baseURL: "http://127.0.0.1:5178", trace: "retain-on-failure", channel: process.env.POROS_TEST_BROWSER },
  webServer: [{
    command: "uv run --frozen uvicorn poros_api.public_main:app --host 127.0.0.1 --port 8879",
    cwd: resolve("../api"),
    url: `${api}/api/health`,
    env: {
      POROS_DB_PATH: join(process.env.POROS_SMOKE_DIR, "smoke.sqlite"),
      POROS_LLM_PROVIDER: "openai", POROS_OPENAI_API_KEY: "",
      GEMINI_KEY: "", GEMINI_API_KEY: "", GITHUB_TOKEN: "",
    },
    reuseExistingServer: false,
  }, {
    command: "pnpm exec vite build --outDir dist-smoke && pnpm exec vite preview --outDir dist-smoke --port 5178 --strictPort",
    url: "http://127.0.0.1:5178",
    env: { VITE_API_BASE_URL: api },
    reuseExistingServer: false,
    timeout: 120000,
  }],
});
