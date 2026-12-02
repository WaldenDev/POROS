import { test, expect, type Page } from "@playwright/test";
import { sessionFixture } from "./session-fixture";
import { DEFAULT_SESSION_UI, type ExplorerSession } from "../src/explorer/sessionTypes";

const repos = Array.from({ length: 8 }, (_, i) => ({ id: String(i), name: `tools/project-${i}`,
  stars: 1000 + i, language: "TypeScript", description: "A local developer tool",
  avatar: "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y9ZlWQAAAAASUVORK5CYII=",
  topics: [i % 2 ? "memory" : "coding", "tools"], url: `https://github.com/tools/project-${i}` }));
function seed(): ExplorerSession {
  return { id: "toolbar", title: "工具栏测试", revision: 0, updated_at: "2026-11-30", messages: [], head_run_id: null,
    latest_run: null, view: { graph: { repos, edges: [], warnings: [] }, atlas: null, ui: { ...DEFAULT_SESSION_UI } } };
}
async function setup(page: Page) {
  const fixture = sessionFixture(seed()), searches: object[] = [];
  await page.route("**/api/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/graph-history")) return route.fulfill({ json: {
      versions: [{ id: 1, projects: 8 }], current_version_id: 1, current_position: 1, total: 1,
    } });
    if (await fixture.handle(route)) return;
    if (path.endsWith("/search")) {
      searches.push(route.request().postDataJSON());
      return route.fulfill({ json: { repos, edges: [], warnings: [] } });
    }
    throw Error(`Unexpected model/tool call: ${path}`);
  });
  await page.goto("/");
  await expect(page.locator(".repo-index-row")).toHaveCount(8);
  return { fixture, searches };
}

for (const width of [1440, 1024, 390, 320]) {
  test(`bottom toolbar, local filters and contextual selection at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    const { searches } = await setup(page);
    const tools = page.getByLabel("图谱工具栏", { exact: true });
    const canvas = page.locator(".graph-scene canvas");
    await expect(canvas).toBeVisible();
    await expect(page.locator(".topic-band, .explorer-controls, .project-selection")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "换一批", exact: true })).toHaveCount(0);
    await expect(page.getByRole("heading", { name: "探索索引", exact: true })).toHaveCount(0);
    await expect(page.locator(".graph-count")).not.toBeVisible();
    const before = (await canvas.boundingBox())!;
    const bar = (await tools.boundingBox())!;
    expect(bar.y).toBeGreaterThanOrEqual(before.y + before.height - 1);
    if (width > 760) {
      const chat = (await page.locator(".agent-sidebar").boundingBox())!;
      expect(bar.x + bar.width).toBeLessThanOrEqual(chat.x + 1);
    }
    await tools.getByLabel("筛选", { exact: true }).click();
    await page.getByLabel("查找 Topic", { exact: true }).fill("mem");
    await page.getByRole("navigation", { name: "主题筛选" }).getByRole("button", { name: "memory", exact: true }).click();
    await expect(page.locator(".repo-index-row")).toHaveCount(4);
    await expect(tools.getByLabel("当前筛选条件")).toContainText("memory");
    const popup = (await page.locator(".filter-panel").boundingBox())!;
    expect(popup.x).toBeGreaterThanOrEqual(0); expect(popup.x + popup.width).toBeLessThanOrEqual(width);
    expect(popup.y).toBeGreaterThanOrEqual(0);
    await page.keyboard.press("Escape");
    await expect(page.locator(".filter-panel")).not.toBeVisible();
    await expect(tools.getByLabel("筛选", { exact: true })).toBeFocused();
    await page.getByRole("button", { name: "清除主题筛选 memory", exact: true }).click();
    await expect(page.locator(".repo-index-row")).toHaveCount(8);
    await tools.getByRole("button", { name: "多选", exact: true }).click();
    await expect(page.locator(".project-selection")).toBeVisible();
    await expect(page.getByRole("button", { name: "查看选集", exact: true })).toHaveCount(0);
    for (let i = 0; i < 7; i++) await page.locator(".repo-index").getByRole("checkbox", { name: `选择 tools/project-${i}`, exact: true }).check();
    await expect(page.locator(".selection-item")).toHaveCount(7);
    await expect(page.locator(".repo-index").getByRole("checkbox", { name: "选择 tools/project-7", exact: true })).toBeDisabled();
    const after = (await canvas.boundingBox())!;
    expect(after.width).toBe(before.width); expect(after.height).toBe(before.height);
    await tools.getByRole("button", { name: "多选", exact: true }).click();
    await expect(page.locator(".project-selection")).toBeVisible();
    await page.getByRole("button", { name: "查看选集", exact: true }).click();
    await expect(page.getByRole("dialog")).toContainText("项目选集 · 7");
    await page.getByRole("button", { name: "关闭选集", exact: true }).click();
    await page.getByRole("button", { name: "清空选集", exact: true }).click();
    await expect(page.locator(".project-selection")).toHaveCount(0);
    await tools.getByLabel("筛选", { exact: true }).click();
    await tools.getByLabel("显示设置", { exact: true }).click();
    await expect(page.locator(".filter-panel")).not.toBeVisible();
    await expect(page.getByRole("checkbox", { name: "Topic 节点", exact: true })).toBeVisible();
    await page.getByRole("tab", { name: "项目", exact: true }).click();
    await expect(page.locator(".graph-display[open]")).toHaveCount(0);
    expect(searches).toHaveLength(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    if (width > 760) expect(await page.evaluate(() => document.documentElement.scrollHeight)).toBeLessThanOrEqual(900);
    await page.screenshot({ path: `test-results/toolbar-${width}.png`, fullPage: true });
  });
}

test("search settings remain explicit and invalid values block submission", async ({ page }) => {
  const { searches } = await setup(page);
  const tools = page.getByLabel("图谱工具栏", { exact: true });
  await tools.getByLabel("筛选", { exact: true }).click();
  await tools.getByLabel("最低 Star", { exact: true }).selectOption("custom");
  await tools.getByLabel("自定义最低 Star", { exact: true }).fill("-1");
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "随便看看", exact: true }).click();
  await expect(page.locator(".search-filters[open]")).toHaveCount(1);
  expect(searches).toHaveLength(0);
  await tools.getByLabel("最低 Star", { exact: true }).selectOption("1000");
  await tools.getByLabel("主要语言", { exact: true }).selectOption("TypeScript");
  expect(searches).toHaveLength(0);
  await tools.getByRole("button", { name: "搜索", exact: true }).click();
  await expect.poll(() => searches.length).toBe(1);
  expect(searches[0]).toMatchObject({ filters: { min_stars: 1000, language: "TypeScript", pushed_days: null } });
  await expect(tools.getByLabel("当前筛选条件")).toContainText("Star ≥ 1,000 · TypeScript");
});
