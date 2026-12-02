import { test, expect } from "@playwright/test";
import { sessionFixture } from "./session-fixture";
import { DEFAULT_SESSION_UI, type ExplorerSession } from "../src/explorer/sessionTypes";

const version = "a".repeat(64), document = "b".repeat(64);
const repo = { id: "1", name: "owner/memory", description: "Local memory", stars: 1000, topics: [],
  language: "Python", avatar: "https://github.com/identicons/owner.png", url: "https://github.com/owner/memory", baseline_dossier_id: version,
  baseline_summary: { role: "library" as const, purpose: "本地持久记忆存储" } };
const dossier = { status: "ready", dossier: { id: version, kind: "baseline", model: "test-model", prompt_version: "readme.baseline.1",
  created_at: "2026-11-30", reading: { complete: true, characters: 5000, ranges: [[1, 200]] },
  understanding: { repo_id: "1", name: repo.name, role: "library", fetched_at: "2026-11-30", snapshot_hash: "snapshot",
    facts: [{ id: "fact1", repo_id: "1", kind: "purpose", claim: "本地持久记忆存储", citation: { document_id: "readme",
      document_version_id: document, excerpt: "Local persistent memory for coding agents.", kind: "readme", start_line: 5, end_line: 5,
      url: "https://github.com/owner/memory/blob/commit/README.md#L5", snapshot_hash: "snapshot" } }], unknowns: ["并发写入行为尚未验证"] } },
  documents: [{ id: document, path: "README.md", url: repo.url, kind: "readme", commit_sha: "commit", completeness: "complete", range: [1, 200], sections: [] }] };

function seed(pinned = true): ExplorerSession {
  return { id: "dossier-test", title: "档案展示", revision: 0, updated_at: "2026-11-30", head_run_id: null, messages: [], latest_run: null,
    view: { graph: { repos: [{ ...repo, baseline_dossier_id: pinned ? version : undefined }], edges: [], warnings: [] },
      atlas: null, ui: { ...DEFAULT_SESSION_UI } } };
}

for (const width of [1440, 390]) {
  test(`pinned facts and local source render without search or model calls at ${width}px`, async ({ page }) => {
    const fixture = sessionFixture(seed());
    const requests: string[] = [];
    await page.route("**/api/**", async route => {
      if (await fixture.handle(route)) return;
      const url = new URL(route.request().url()); requests.push(url.pathname);
      expect(route.request().method()).toBe("GET");
      if (url.pathname.endsWith("/dossier")) {
        expect(url.searchParams.get("version")).toBe(version);
        return route.fulfill({ json: dossier });
      }
      if (url.pathname.includes("/documents/")) {
        const start = Number(url.searchParams.get("start_line"));
        return route.fulfill({ json: { id: document, path: "README.md", url: repo.url, range: [start, start + 79], total_range: [1, 200],
          lines: Array.from({ length: 80 }, (_, i) => ({ number: start + i, text: i ? "README content " + i : "<script>not executable</script>" })) } });
      }
      if (url.pathname.endsWith("/repos/owner/memory")) return route.fulfill({ json: repo });
      throw Error(`Unexpected request ${url.pathname}`);
    });
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/");
    await page.locator(".repo-index-row button").click();
    const dialog = page.getByRole("dialog", { name: "项目详情 owner/memory" });
    await expect(dialog.getByLabel("README 基础档案")).toBeVisible();
    await expect(dialog).toContainText("README 基础分析完成");
    await expect(dialog).toContainText("并发写入行为尚未验证");
    await dialog.getByText("原文依据 · L5", { exact: true }).click();
    await expect(dialog).toContainText("Local persistent memory for coding agents.");
    await dialog.getByRole("button", { name: "查看本地上下文" }).click();
    await expect(dialog.getByLabel("本地原文")).toContainText("<script>not executable</script>");
    await expect(dialog.locator("script")).toHaveCount(0);
    await dialog.getByRole("button", { name: "下一段原文" }).click();
    await expect(dialog.getByLabel("本地原文")).toContainText("L85–164");
    await dialog.getByRole("button", { name: "关闭原文" }).click();
    const bounds = await dialog.evaluate(el => ({ width: el.getBoundingClientRect().width, scroll: el.scrollWidth, client: el.clientWidth }));
    expect(bounds.width).toBeLessThan(width); expect(bounds.scroll).toBeLessThanOrEqual(bounds.client);
    await dialog.screenshot({ path: `test-results/dossier-${width}.png` });
    await page.keyboard.press("Escape");
    await page.reload();
    await page.locator(".repo-index-row button").click();
    await expect(dialog).toContainText("README 基础分析完成");
    expect(requests.every(p => p.includes("/repos/") || p.includes("/documents/"))).toBe(true);
  });
}

test("legacy node does not silently load latest dossier", async ({ page }) => {
  const fixture = sessionFixture(seed(false));
  await page.route("**/api/**", async route => {
    if (await fixture.handle(route)) return;
    expect(new URL(route.request().url()).pathname).toBe("/api/explore/repos/owner/memory");
    return route.fulfill({ json: { ...repo, baseline_dossier_id: undefined } });
  });
  await page.goto("/");
  await page.locator(".repo-index-row button").click();
  await expect(page.getByRole("dialog")).toContainText("历史节点 · 尚未建立 README 基础档案");
});

test("missing pinned dossier is explicit and retry never changes version", async ({ page }) => {
  const fixture = sessionFixture(seed());
  let attempts = 0, recovered = false;
  await page.route("**/api/**", async route => {
    if (await fixture.handle(route)) return;
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/dossier")) {
      expect(url.searchParams.get("version")).toBe(version);
      attempts++;
      if (!recovered) return route.fulfill({ status: 409, json: { detail: "本地材料缺失" } });
      return route.fulfill({ json: dossier });
    }
    return route.fulfill({ json: repo });
  });
  await page.goto("/"); await page.locator(".repo-index-row button").click();
  await expect(page.getByRole("alert")).toContainText("本地材料缺失");
  recovered = true;
  await page.getByRole("button", { name: "重试档案" }).click();
  await expect(page.getByRole("dialog")).toContainText("README 基础分析完成");
  expect(attempts).toBeGreaterThanOrEqual(2);
});
