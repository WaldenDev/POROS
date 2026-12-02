import { test, expect } from "@playwright/test";
import { readFileSync } from "node:fs";
import { sessionFixture } from "./session-fixture";
const recording = JSON.parse(readFileSync(new URL("../src/explorer/debug/local-llm.json", import.meta.url), "utf8"));

test("Enter sends once, Shift+Enter adds a newline, and IME confirmation does not send", async ({ page }) => {
  const sessions = sessionFixture();
  const submitted: string[] = [];
  await page.route("**/api/**", async route => {
    if (await sessions.handle(route)) return;
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/explore/agent/runs") {
      submitted.push(route.request().postDataJSON().messages.at(-1).content);
      return route.fulfill({ json: { id: "keyboard-test" } });
    }
    if (path === "/api/explore/agent/runs/keyboard-test") return route.fulfill({ json: {
      id: "keyboard-test", status: "running", events: [], graph: null, atlas: null, answer: "", error: "",
    } });
    throw new Error(`Unexpected request ${path}`);
  });
  await page.goto("/");
  const input = page.getByRole("textbox", { name: "探索需求" });
  await input.fill("   ");
  await input.press("Enter");
  expect(submitted).toHaveLength(0);
  await input.fill("比较两个项目");
  await input.press("Shift+Enter");
  await expect(input).toHaveValue("比较两个项目\n");
  await input.press("End");
  await input.press("a");
  await input.dispatchEvent("keydown", { key: "Enter", isComposing: true });
  await input.dispatchEvent("keydown", { key: "Enter", keyCode: 229 });
  await input.dispatchEvent("keydown", { key: "Enter", repeat: true });
  expect(submitted).toHaveLength(0);
  await input.press("Enter");
  await expect.poll(() => submitted.length).toBe(1);
  expect(submitted[0]).toBe("比较两个项目\na");
  await expect(input).toBeDisabled();
  await input.dispatchEvent("keydown", { key: "Enter" });
  expect(submitted).toHaveLength(1);
});

for (const width of [1440, 390]) {
  test(`chat drives the map and preserves follow-up context at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 1000 });
    const errors: string[] = [];
    page.on("pageerror", e => errors.push(e.message));
    let turns = 0;
    const sessions = sessionFixture();
    await page.route("**/api/**", async route => {
      if (await sessions.handle(route)) return;
      const path = new URL(route.request().url()).pathname;
      expect(new URL(route.request().url()).origin).toBe("http://127.0.0.1:8787");
      if (path === "/api/explore/agent/runs") {
        const body = route.request().postDataJSON();
        turns++;
        if (turns === 2) {
          expect(body.previous_run_id).toBe("test-agent-1");
          expect(body.messages).toHaveLength(3);
        }
        return route.fulfill({ json: { id: `test-agent-${turns}` } });
      }
      if (path.startsWith("/api/explore/agent/runs/"))
        return route.fulfill({ json: {
          id: `test-agent-${turns}`, status: "completed", events: ["搜索项目", "整理材料"],
          graph: { ...recording.result, query: "local llm" }, atlas: recording.result.atlas,
          answer: turns === 1 ? "已根据需求检索并整理项目。" : "这些项目的主要区别如下。", error: "",
        } });
      throw new Error(`Unexpected request ${path}`);
    });
    await page.goto("/");
    await page.getByRole("textbox", { name: "探索需求" }).fill("寻找本地模型工具，整理它们的关系");
    await page.getByRole("button", { name: "发送需求" }).click();
    await expect(page.getByRole("log")).toContainText("已根据需求检索并整理项目。");
    await expect(page.locator(".repo-index-row")).toHaveCount(12);
    await expect(page.locator(".graph-count")).toContainText("12 NODES / 8 LINKS");
    await page.getByRole("textbox", { name: "探索需求" }).fill("它们的主要区别是什么？");
    await page.getByRole("button", { name: "发送需求" }).click();
    await expect(page.getByRole("log")).toContainText("这些项目的主要区别如下。");
    const graph = (await page.locator(".atlas-stage").boundingBox())!;
    const cards = (await page.locator(".inspector").boundingBox())!;
    const chat = (await page.locator(".agent-sidebar").boundingBox())!;
    expect(cards.y).toBeGreaterThanOrEqual(graph.y + graph.height - 2);
    if (width > 760) expect(chat.x).toBeGreaterThanOrEqual(graph.x + graph.width - 2);
    else expect(chat.y).toBeLessThan(graph.y);
    await page.waitForTimeout(2000);
    await page.screenshot({ path: `test-results/agent-${width}.png`, fullPage: true });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    expect(errors).toEqual([]);
  });
}

test("missing agent endpoint explains stale backend instead of bare Not Found", async ({ page }) => {
  const sessions = sessionFixture();
  await page.route("**/api/**", async route => {
    if (await sessions.handle(route)) return;
    return route.fulfill({ status: 404, json: { detail: "Not Found" } });
  });
  await page.goto("/");
  await page.getByRole("textbox", { name: "探索需求" }).fill("寻找个性化 coding agent");
  await page.getByRole("button", { name: "发送需求" }).click();
  await expect(page.getByRole("alert")).toContainText("当前后端缺少此接口");
  await expect(page.getByRole("alert")).toContainText("8787");
  await expect(page.getByRole("textbox", { name: "探索需求" })).toHaveValue("寻找个性化 coding agent");
});

for (const width of [1440, 390]) {
  test(`star settings and resumable chat keep the map at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 1000 });
    const errors: string[] = [];
    page.on("pageerror", error => errors.push(error.message));
    let starts = 0;
    let polls = 0;
    const sessions = sessionFixture();
    await page.route("**/api/**", async route => {
      if (await sessions.handle(route)) return;
      const path = new URL(route.request().url()).pathname;
      if (path === "/api/explore/agent/runs") {
        const body = route.request().postDataJSON();
        starts++;
        if (starts === 1) {
          expect(body.filters).toEqual({ min_stars: 5000 });
          expect(body.resume).toBe(false);
        } else {
          expect(body.resume).toBe(true);
          expect(body.previous_run_id).toBe("paused-run");
          expect(body.filters).toBeUndefined();
          expect(body.repositories).toBeUndefined();
          expect(body.messages[0].content).toContain("coding agent");
        }
        return route.fulfill({ json: { id: starts === 1 ? "paused-run" : "resumed-run" } });
      }
      if (path === "/api/explore/agent/runs/paused-run") {
        polls++;
        return route.fulfill({ json: {
          id: "paused-run", status: polls === 1 ? "running" : "paused", can_continue: polls > 1,
          budget: { used: polls === 1 ? 9 : 10, limit: 10 }, events: ["检索候选"],
          graph: { ...recording.result, query: "coding agent" }, atlas: recording.result.atlas,
          answer: polls === 1 ? "" : "本轮 10 步已用完，已有成果保留。", error: "",
        } });
      }
      if (path === "/api/explore/agent/runs/resumed-run") return route.fulfill({ json: {
        id: "resumed-run", status: "completed", can_continue: false,
        budget: { used: 1, limit: 10 }, events: ["复用已有候选与材料"],
        graph: { ...recording.result, query: "coding agent" }, atlas: recording.result.atlas,
        answer: "已复用已有材料完成整理，没有重新检索。", error: "",
      } });
      throw new Error(`Unexpected request ${path}`);
    });
    await page.goto("/");
    await page.getByRole("combobox", { name: "对话最低 Star" }).selectOption("5000");
    await page.getByRole("textbox", { name: "探索需求" }).fill("寻找个性化 coding agent");
    await page.getByRole("button", { name: "发送需求" }).click();
    await expect(page.getByRole("combobox", { name: "对话最低 Star" })).toBeDisabled();
    await expect(page.getByRole("button", { name: "继续探索", exact: true })).toBeEnabled();
    await expect(page.getByRole("log")).toContainText("Star ≥ 5,000");
    await expect(page.locator(".repo-index-row")).toHaveCount(12);
    await expect(page.getByRole("combobox", { name: "对话最低 Star" })).toBeEnabled();
    await page.screenshot({ path: `test-results/agent-paused-${width}.png`, fullPage: true });
    // New draft settings do not silently alter the original paused task.
    await page.getByRole("combobox", { name: "对话最低 Star" }).selectOption("10000");
    await page.getByRole("textbox", { name: "探索需求" }).fill("下一条尚未发送的需求");
    await page.getByRole("button", { name: "继续探索", exact: true }).click();
    await expect(page.getByRole("log")).toContainText("已复用已有材料完成整理");
    await expect(page.getByRole("button", { name: "已继续", exact: true })).toBeDisabled();
    await expect(page.getByRole("textbox", { name: "探索需求" })).toHaveValue("下一条尚未发送的需求");
    await expect(page.locator(".repo-index-row")).toHaveCount(12);
    expect(starts).toBe(2);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    expect(errors).toEqual([]);
  });
}

test("expired continuation reports the problem without clearing the map", async ({ page }) => {
  let starts = 0;
  const sessions = sessionFixture();
  await page.route("**/api/**", async route => {
    if (await sessions.handle(route)) return;
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/explore/agent/runs") {
      starts++;
      if (starts > 1) return route.fulfill({ status: 410, json: { detail: "续跑记录已过期或后端已重启，请重新发送需求；当前图谱仍可使用。" } });
      return route.fulfill({ json: { id: "expired" } });
    }
    return route.fulfill({ json: {
      id: "expired", status: "paused", can_continue: true, events: [],
      graph: { ...recording.result, query: "memory" }, atlas: null,
      answer: "已保留候选，可以继续。", error: "",
    } });
  });
  await page.goto("/");
  await page.getByRole("textbox", { name: "探索需求" }).fill("寻找 memory");
  await page.getByRole("button", { name: "发送需求" }).click();
  await page.getByRole("button", { name: "继续探索", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("续跑记录已过期");
  await expect(page.locator(".repo-index-row")).toHaveCount(12);
});
