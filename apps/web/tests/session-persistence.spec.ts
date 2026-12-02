import { test, expect } from "@playwright/test";
import { readFileSync } from "node:fs";
import { sessionFixture, openSavedSession } from "./session-fixture";
import { DEFAULT_SESSION_UI, type ExplorerSession } from "../src/explorer/sessionTypes";

const recording = JSON.parse(readFileSync(new URL("../src/explorer/debug/local-llm.json", import.meta.url), "utf8"));

for (const width of [1440, 390]) {
  test(`README admission keeps unread candidates out and resumes after reload at ${width}px`, async ({ page }) => {
    const fixture = sessionFixture();
    const candidates = recording.result.repos.slice(0, 2);
    const first = { repos: [{ ...candidates[0], baseline_dossier_id: "baseline-a" }], edges: [], warnings: [], candidates,
      admission: { version: 1, total: 2, accepted: 1, states: [
        { id: candidates[0].id, name: candidates[0].name, status: "ready", reason: "" },
        { id: candidates[1].id, name: candidates[1].name, status: "pending", reason: "reading_budget", message: "本轮阅读预算已用完，后续可接着读" },
      ] } };
    let searches = 0, retries = 0;
    await page.route("**/api/**", async route => {
      if (await fixture.handle(route)) return;
      const path = new URL(route.request().url()).pathname;
      if (path.endsWith("/search")) {
        searches++;
        return route.fulfill({ contentType: "application/x-ndjson", body: [
          { kind: "progress", result: { ...first, repos: [], admission: { ...first.admission, accepted: 0 } }, message: "正在分析 README" },
          { kind: "result", result: first },
        ].map(value => JSON.stringify(value)).join("\n") + "\n" });
      }
      if (path.endsWith("/admission")) {
        retries++;
        const saved = route.request().postDataJSON().graph;
        expect(saved.candidates).toHaveLength(2);
        expect(saved.repos).toHaveLength(1);
        return route.fulfill({ contentType: "application/x-ndjson", body: JSON.stringify({ kind: "result", result: {
          ...first, repos: candidates.map((repo: object) => ({ ...repo, baseline_dossier_id: "baseline-ready" })),
          admission: { ...first.admission, accepted: 2, states: [] },
        } }) + "\n" });
      }
      throw new Error(`Unexpected request: ${path}`);
    });
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/");
    await page.getByRole("button", { name: "随便看看", exact: true }).click();
    await expect(page.locator(".repo-index-row")).toHaveCount(1);
    await expect(page.locator(".graph-count")).toContainText("1 NODES");
    await page.getByLabel("待整理候选").locator("summary").click();
    await expect(page.getByLabel("待整理候选")).toContainText(candidates[1].name);
    await page.screenshot({ path: `test-results/readme-admission-${width}.png`, fullPage: true });
    await expect.poll(() => [...fixture.sessions.values()][0]?.view.graph?.candidates?.length).toBe(2);
    await page.reload();
    await expect(page.locator(".repo-index-row")).toHaveCount(1);
    await page.getByLabel("待整理候选").locator("summary").click();
    await page.getByRole("button", { name: "继续整理候选" }).click();
    await expect(page.locator(".repo-index-row")).toHaveCount(2);
    await expect(page.locator(".graph-count")).toContainText("2 NODES");
    await expect(page.getByLabel("待整理候选")).toHaveCount(0);
    expect(searches).toBe(1); expect(retries).toBe(1);
  });
}

for (const width of [1440, 390]) {
  test(`history previews wider maps without saving or moving the live cursor at ${width}px`, async ({ page }) => {
    const seed = paused(); seed.latest_run = null; seed.head_run_id = null;
    const previous = structuredClone(seed.view);
    seed.view.graph!.repos = seed.view.graph!.repos.slice(0, 2);
    const fixture = sessionFixture(seed);
    let previews = 0;
    await page.route("**/api/**", async route => {
      const path = new URL(route.request().url()).pathname;
      if (path.includes("/states/")) {
        previews++;
        return route.fulfill({ json: { state_id: "saved:current", branch_id: "saved:main", label: "保存进度",
          view: previous, messages: seed.messages.slice(0, 1) } });
      }
      if (await fixture.handle(route)) return;
      throw new Error(`Unexpected model/tool call: ${path}`);
    });
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/");
    await expect(page.locator(".repo-index-row")).toHaveCount(2);
    await page.getByRole("button", { name: "探索记录", exact: true }).click();
    await page.getByText("历史记录 · 1", { exact: true }).click();
    await page.getByRole("button", { name: "预览 保存进度", exact: true }).click();
    await expect(page.locator(".repo-index-row")).toHaveCount(12);
    await expect(page.getByRole("region", { name: "历史预览" })).toBeVisible();
    await expect(page.getByRole("textbox", { name: "探索需求" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "搜索", exact: true })).toBeDisabled();
    expect(fixture.sessions.get("saved")!.view.graph!.repos).toHaveLength(2);
    await page.reload();
    await expect(page.locator(".repo-index-row")).toHaveCount(2);
    await expect(page.getByRole("textbox", { name: "探索需求" })).toBeVisible();
    await expect(page.getByRole("log")).toContainText("上轮已保存，可以继续。");
    expect(previews).toBe(1);
  });
}

for (const width of [1440, 390]) {
  test(`display toggles, detail popup and bounded workspace at ${width}px`, async ({ page }) => {
    const seed = paused(); seed.latest_run = null; seed.head_run_id = null;
    const fixture = sessionFixture(seed);
    await page.route("**/api/**", async route => {
      if (await fixture.handle(route)) return;
      if (route.request().method() === "GET" && new URL(route.request().url()).pathname.includes("/repos/"))
        return route.fulfill({ json: { ...seed.view.graph!.repos[0], license: "MIT", open_issues: 7 } });
      throw new Error(`Unexpected model/tool call: ${route.request().url()}`);
    });
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/");
    await expect(page.locator(".graph-scene canvas")).toBeVisible();
    await expect(page.getByLabel("图谱工具栏").getByRole("button", { name: "多选", exact: true })).toBeVisible();
    await page.getByLabel("显示设置", { exact: true }).click();
    await expect(page.getByRole("checkbox", { name: "Topic 节点", exact: true })).toBeVisible();
    await expect(page.locator(".topic-band input")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "项目对话，待接入" })).toHaveCount(0);
    await page.getByRole("checkbox", { name: "Topic 节点", exact: true }).check();
    await page.getByRole("checkbox", { name: "连线", exact: true }).uncheck();
    await expect(page.locator(".graph-scene")).toHaveAttribute("data-show-topics", "true");
    await expect(page.locator(".graph-count")).toContainText("/ 0 LINKS");
    await expect.poll(() => fixture.sessions.get("saved")!.view.ui.showLinks).toBe(false);
    await page.reload();
    await page.getByLabel("显示设置", { exact: true }).click();
    await expect(page.getByRole("checkbox", { name: "Topic 节点", exact: true })).toBeChecked();
    await expect(page.getByRole("checkbox", { name: "连线", exact: true })).not.toBeChecked();
    await page.keyboard.press("Escape");
    await expect(page.locator(".graph-scene canvas")).toBeVisible();
    await expect(page.locator(".graph-label.repo").first()).toBeVisible();
    const screenshot = await page.locator(".graph-scene canvas").screenshot();
    const coloredPixels = await page.evaluate(async encoded => {
      const image = new Image(); image.src = `data:image/png;base64,${encoded}`; await image.decode();
      const canvas = document.createElement("canvas"); canvas.width = image.width; canvas.height = image.height;
      const ctx = canvas.getContext("2d")!; ctx.drawImage(image, 0, 0);
      const pixels = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
      let colored = 0;
      for (let i = 0; i < pixels.length; i += 4)
        if (Math.max(pixels[i], pixels[i + 1], pixels[i + 2]) - Math.min(pixels[i], pixels[i + 1], pixels[i + 2]) > 20) colored++;
      return colored;
    }, screenshot.toString("base64"));
    expect(coloredPixels).toBeGreaterThan(100);
    const bounds = await page.evaluate(() => ({ width: document.documentElement.scrollWidth, height: document.documentElement.scrollHeight }));
    expect(bounds.width).toBeLessThanOrEqual(width);
    if (width > 760) expect(bounds.height).toBeLessThanOrEqual(900);
    await page.screenshot({ path: `test-results/workspace-bounded-${width}.png`, fullPage: true });
    const graphLabel = page.locator(".graph-label.repo").first();
    const name = (await graphLabel.getAttribute("aria-label"))!.replace(/^查看 /, "");
    await graphLabel.click();
    const dialog = page.getByRole("dialog", { name: /项目详情/ });
    await expect(dialog).toBeVisible();
    await expect(dialog).toContainText(name);
    await expect(page.locator(".repo-index-row")).toHaveCount(12);
    await page.screenshot({ path: `test-results/repo-popup-${width}.png`, fullPage: true });
    await page.keyboard.press("Escape");
    await expect(dialog).not.toBeVisible();
  });
}
function paused(): ExplorerSession {
  const graph = { ...recording.result, query: "coding memory" };
  return { id: "saved", title: "记忆项目探索", revision: 0, updated_at: "2026-11-26", head_run_id: "old-run",
    messages: [{ id: "user", run_id: "old-run", role: "user", content: "寻找 coding agent 记忆机制" },
      { id: "old-run:assistant", run_id: "old-run", role: "assistant", content: "上轮已保存，可以继续。" }],
    view: { graph, atlas: recording.result.atlas, ui: { ...DEFAULT_SESSION_UI, draft: "尚未发送的补充要求", starChoice: "1000",
      selected_ids: graph.repos.slice(0, 2).map((r: { id: string }) => r.id) } },
    latest_run: { id: "old-run", status: "paused", stop_reason: "step_limit", can_continue: true, events: ["检索已完成"],
      graph, atlas: recording.result.atlas, answer: "上轮已保存，可以继续。", error: "", budget: { used: 10, limit: 10 } } };
}

test("persisted usage distinguishes retries, steps and project counts", async ({ page }) => {
  const seed = paused();
  seed.latest_run!.metrics = { version: 1, model: { requests: 3, attempts: 5, retries: 2 },
    by_source: { agent: { requests: 1, attempts: 2, retries: 1 }, analysis: { requests: 2, attempts: 3, retries: 1 } },
    projects: { candidates: 30, displayed: 12, with_materials: 2 }, partial: false };
  const fixture = sessionFixture(seed);
  await page.route("**/api/**", async route => {
    if (await fixture.handle(route)) return;
    throw new Error("Usage display must not call models");
  });
  await page.goto("/");
  await page.locator(".agent-metrics summary").click();
  await expect(page.locator(".agent-metrics")).toContainText("模型尝试 5 次 · 其中重试 2 次");
  await expect(page.locator(".agent-metrics dl")).toContainText("候选池（含历史）30");
  await expect(page.locator(".agent-metrics dl")).toContainText("已有材料（含复用）2");
  await page.screenshot({ path: "test-results/agent-metrics-desktop.png", fullPage: true });
  await page.setViewportSize({ width: 390, height: 1000 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: "test-results/agent-metrics-mobile.png", fullPage: true });
  await page.reload();
  await expect(page.locator(".agent-metrics summary")).toContainText("模型尝试 5 次");
});

for (const width of [1440, 390]) {
  test(`reload, resume and conversation switching preserve matching graph at ${width}px`, async ({ page }) => {
    const fixture = sessionFixture(paused());
    let starts = 0;
    const errors: string[] = [];
    page.on("pageerror", e => errors.push(e.message));
    await page.setViewportSize({ width, height: 1000 });
    await page.route("**/api/**", async route => {
      if (await fixture.handle(route)) return;
      const path = new URL(route.request().url()).pathname;
      if (path === "/api/explore/agent/runs") {
        const body = route.request().postDataJSON();
        expect(body.session_id).toBe("saved"); expect(body.previous_run_id).toBe("old-run"); expect(body.resume).toBe(true);
        starts++;
        fixture.sessions.get("saved")!.messages.push({ id: "next:user", run_id: "next", role: "user", content: "继续上一轮探索，复用已有成果。" });
        return route.fulfill({ json: { id: "next", session_id: "saved" } });
      }
      if (path === "/api/explore/agent/runs/next") return route.fulfill({ json: fixture.publish("saved", {
        ...paused().latest_run!, id: "next", status: "completed", can_continue: false,
        answer: "续跑完成，复用了已有证据。", budget: { used: 1, limit: 10 },
      }) });
      throw new Error(`Unexpected paid/tool request: ${path}`);
    });
    await page.goto("/");
    await expect(page.getByRole("log")).toContainText("寻找 coding agent 记忆机制");
    await expect(page.locator(".repo-index-row")).toHaveCount(12);
    await expect(page.locator(".graph-count")).toContainText("12 NODES / 8 LINKS");
    await expect(page.getByRole("textbox", { name: "探索需求" })).toHaveValue("尚未发送的补充要求");
    await expect(page.getByRole("combobox", { name: "对话最低 Star" })).toHaveValue("1000");
    await expect(page.getByRole("heading", { name: "已选 2 / 7" })).toBeVisible();
    await page.getByRole("button", { name: "列表", exact: true }).click();
    await page.getByRole("textbox", { name: "探索需求" }).fill("刷新后还应在的草稿");
    await expect.poll(() => fixture.sessions.get("saved")!.view.ui.draft).toBe("刷新后还应在的草稿");
    await expect.poll(() => fixture.sessions.get("saved")!.view.ui.viewMode).toBe("list");
    await page.reload();
    await expect(page.getByRole("button", { name: "列表", exact: true })).toHaveAttribute("aria-pressed", "true");
    await expect(page.getByRole("textbox", { name: "探索需求" })).toHaveValue("刷新后还应在的草稿");
    expect(starts).toBe(0);
    await page.getByRole("button", { name: "继续探索", exact: true }).click();
    await expect(page.getByRole("log")).toContainText("续跑完成，复用了已有证据。");
    await page.reload();
    await expect(page.getByRole("log").getByText("续跑完成，复用了已有证据。", { exact: true })).toHaveCount(1);
    expect(starts).toBe(1);
    await page.getByRole("button", { name: "新建会话", exact: true }).click();
    await expect(page.getByRole("log")).not.toContainText("续跑完成");
    await expect(page.locator(".repo-index-row")).toHaveCount(0);
    await openSavedSession(page, "记忆项目探索");
    await expect(page.getByRole("log")).toContainText("续跑完成");
    await expect(page.locator(".repo-index-row")).toHaveCount(12);
    await page.getByRole("button", { name: "图谱", exact: true }).click();
    await expect(page.locator(".graph-scene canvas")).toBeVisible();
    await page.screenshot({ path: `test-results/session-restored-${width}.png`, fullPage: true });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    expect(errors).toEqual([]);
  });
}

test("reopening an active task reconnects polling without submitting it again", async ({ page }) => {
  const seed = paused();
  seed.messages = seed.messages.slice(0, 1);
  seed.latest_run = { ...seed.latest_run!, status: "running", can_continue: false, answer: "" };
  const fixture = sessionFixture(seed);
  let complete = false, polls = 0;
  await page.route("**/api/**", async route => {
    if (await fixture.handle(route)) return;
    expect(route.request().method()).toBe("GET");
    expect(new URL(route.request().url()).pathname).toBe("/api/explore/agent/runs/old-run");
    polls++;
    return route.fulfill({ json: complete ? fixture.publish("saved", {
      ...seed.latest_run!, status: "completed", answer: "后台任务已完成，未重发。",
    }) : { ...seed.latest_run!, session_revision: fixture.sessions.get("saved")!.revision } });
  });
  await page.goto("/");
  await expect(page.getByRole("button", { name: "停止探索" })).toBeVisible();
  await page.reload();
  complete = true;
  await expect(page.getByRole("log")).toContainText("后台任务已完成，未重发。");
  expect(polls).toBeGreaterThanOrEqual(2);
});

test("stale tab save reports a conflict rather than overwriting newer state", async ({ page }) => {
  const fixture = sessionFixture(paused());
  await page.route("**/api/**", async route => {
    if (await fixture.handle(route)) return;
    throw new Error("No model or search requests expected");
  });
  await page.goto("/");
  await expect(page.getByRole("textbox", { name: "探索需求" })).toBeVisible();
  await expect.poll(() => fixture.sessions.get("saved")!.revision).toBeGreaterThan(0);
  fixture.sessions.get("saved")!.revision++;
  await page.getByRole("textbox", { name: "探索需求" }).fill("旧页面不能覆盖其他窗口");
  await expect(page.getByRole("alert")).toContainText("未覆盖新内容");
  expect(fixture.sessions.get("saved")!.view.ui.draft).not.toBe("旧页面不能覆盖其他窗口");
  await page.getByRole("button", { name: "重新载入会话" }).click();
  await expect(page.getByRole("alert")).toHaveCount(0);
});

test("transient polling disconnect reconnects and applies the same final graph to list and canvas", async ({ page }) => {
  const seed = paused();
  seed.messages = seed.messages.slice(0, 1);
  seed.latest_run = { ...seed.latest_run!, status: "running", answer: "", can_continue: false };
  const fixture = sessionFixture(seed);
  let polls = 0;
  let recovered = false;
  const graph = { ...seed.view.graph!, repos: seed.view.graph!.repos.slice(0, 2), edges: [], atlas: undefined };
  await page.route("**/api/**", async route => {
    if (await fixture.handle(route)) return;
    expect(route.request().method()).toBe("GET");
    expect(new URL(route.request().url()).pathname).toBe("/api/explore/agent/runs/old-run");
    polls++;
    if (!recovered) return route.fulfill({ status: 503, json: { detail: "temporary disconnect" } });
    return route.fulfill({ json: fixture.publish("saved", {
      ...seed.latest_run!, graph, atlas: null, status: "completed", answer: "保留两个项目，未重新执行。",
    }) });
  });
  await page.goto("/");
  await expect(page.getByRole("alert")).toContainText("自动重连");
  await expect(page.getByRole("button", { name: "停止探索" })).toBeVisible();
  recovered = true;
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  await expect(page.getByRole("log")).toContainText("保留两个项目，未重新执行。");
  await expect(page.locator(".repo-index-row")).toHaveCount(2);
  await expect(page.locator(".graph-count")).toContainText("2 NODES / 0 LINKS");
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect(polls).toBeGreaterThanOrEqual(2);
});

test("returning to a clean page adopts newer server graph and messages without new agent requests", async ({ page }) => {
  const seed = paused();
  const fixture = sessionFixture(seed);
  await page.route("**/api/**", async route => {
    if (await fixture.handle(route)) return;
    throw new Error("Focus sync must not submit any model or tool request");
  });
  await page.goto("/");
  await expect(page.locator(".repo-index-row")).toHaveCount(12);
  await expect(page.locator(".agent-chat > header")).toContainText("已保存");
  fixture.publish("saved", { ...seed.latest_run!, graph: { ...seed.view.graph!, repos: seed.view.graph!.repos.slice(0, 2), edges: [] },
    atlas: null, status: "completed", can_continue: false, answer: "另一窗口已裁剪为两个项目。" });
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(page.getByRole("log")).toContainText("另一窗口已裁剪为两个项目。");
  await expect(page.locator(".repo-index-row")).toHaveCount(2);
  await expect(page.locator(".graph-count")).toContainText("2 NODES / 0 LINKS");
});

test("foreground sync does not replace an unsaved draft", async ({ page }) => {
  const seed = paused();
  const fixture = sessionFixture(seed);
  await page.route("**/api/**", async route => {
    if (await fixture.handle(route)) return;
    throw new Error("No model or tool request expected");
  });
  await page.goto("/");
  await expect(page.locator(".agent-chat > header")).toContainText("已保存");
  fixture.sessions.get("saved")!.revision++;
  await page.getByRole("textbox", { name: "探索需求" }).fill("正在编辑，不要覆盖");
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(page.getByRole("alert")).toContainText("未覆盖新内容");
  await expect(page.getByRole("textbox", { name: "探索需求" })).toHaveValue("正在编辑，不要覆盖");
});

for (const width of [1440, 390]) {
  test(`rename preserves drafts; confirmed deletion is permanent at ${width}px`, async ({ page }) => {
    const fixture = sessionFixture(paused());
    await page.setViewportSize({ width, height: 1000 });
    await page.route("**/api/**", async route => {
      if (await fixture.handle(route)) return;
      throw new Error("Session management must not call models or search");
    });
    await page.goto("/");
    await expect(page.getByRole("status", { name: "本轮任务状态" })).toContainText("达到步数上限");
    await page.getByRole("button", { name: "重命名会话", exact: true }).click();
    await page.getByRole("textbox", { name: "会话名称" }).fill(" ");
    await expect(page.getByRole("button", { name: "保存名称" })).toBeDisabled();
    await page.getByRole("textbox", { name: "会话名称" }).fill("个性化 Coding Agent 探索");
    await expect(page.locator(".graph-scene canvas")).toBeAttached();
    await page.screenshot({ path: `test-results/session-rename-${width}.png`, fullPage: true });
    await page.getByRole("button", { name: "保存名称" }).click();
    await expect(page.getByRole("dialog", { name: "重命名会话" })).not.toBeVisible();
    await page.getByRole("button", { name: "探索记录", exact: true }).click();
    await expect(page.getByRole("navigation", { name: "已保存的探索" })).toContainText("个性化 Coding Agent 探索");
    await page.getByRole("button", { name: "关闭探索记录", exact: true }).click();
    await expect(page.getByRole("textbox", { name: "探索需求" })).toHaveValue("尚未发送的补充要求");
    await page.reload();
    await page.getByRole("button", { name: "探索记录", exact: true }).click();
    await expect(page.getByRole("navigation", { name: "已保存的探索" })).toContainText("个性化 Coding Agent 探索");
    await page.getByRole("button", { name: "关闭探索记录", exact: true }).click();
    await page.getByRole("button", { name: "删除会话", exact: true }).click();
    await expect(page.getByRole("dialog", { name: "删除会话" })).toContainText("无法撤销或恢复");
    await page.getByRole("button", { name: "取消", exact: true }).click();
    await expect(page.locator(".repo-index-row")).toHaveCount(12);
    await expect(page.getByRole("textbox", { name: "探索需求" })).toHaveValue("尚未发送的补充要求");
    await expect(page.getByRole("heading", { name: "已选 2 / 7" })).toBeVisible();
    await expect(page.getByRole("log")).toContainText("寻找 coding agent 记忆机制");
    await expect(page.locator(".repo-index-row")).toHaveCount(12);
    await expect(page.getByRole("button", { name: "继续探索", exact: true })).toBeEnabled();
    await expect(page.locator(".agent-messages article p").first()).toHaveCSS("font-size", "15px");
    await expect(page.locator(".repo-index small").first()).toHaveCSS("font-size", "13px");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await expect(page.locator(".graph-scene canvas")).toBeVisible();
    await expect(page.locator(".graph-label.repo").first()).toBeVisible();
    const canvas = await page.locator(".graph-scene canvas").screenshot();
    const colored = await page.evaluate(async encoded => {
      const image = new Image(); image.src = `data:image/png;base64,${encoded}`; await image.decode();
      const surface = document.createElement("canvas"); surface.width = image.width; surface.height = image.height;
      const context = surface.getContext("2d")!; context.drawImage(image, 0, 0);
      const pixels = context.getImageData(0, 0, surface.width, surface.height).data;
      let count = 0;
      for (let i = 0; i < pixels.length; i += 4) if (Math.max(pixels[i], pixels[i + 1], pixels[i + 2]) - Math.min(pixels[i], pixels[i + 1], pixels[i + 2]) > 15) count++;
      return count;
    }, canvas.toString("base64"));
    expect(colored).toBeGreaterThan(100);
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({ path: `test-results/session-managed-${width}.png`, fullPage: true });
    await page.getByRole("button", { name: "删除会话", exact: true }).click();
    await page.getByRole("button", { name: "确认删除", exact: true }).click();
    await expect(page.locator(".repo-index-row")).toHaveCount(0);
    expect(fixture.sessions.has("saved")).toBe(false);
    await page.reload();
    await expect(page.getByRole("log")).not.toContainText("寻找 coding agent");
    await expect(page.getByRole("textbox", { name: "探索需求" })).toHaveValue("");
    await expect(page.getByRole("button", { name: "已删除会话", exact: true })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "撤销删除" })).toHaveCount(0);
    await page.getByRole("button", { name: "探索记录", exact: true }).click();
    await expect(page.getByRole("navigation", { name: "已保存的探索" }).getByRole("button")).toHaveCount(1);
  });
}

test("task labels use execution metadata, not model claims, and survive refresh", async ({ page }) => {
  const seed = paused();
  const fixture = sessionFixture(seed);
  await page.route("**/api/**", async route => {
    if (await fixture.handle(route)) return;
    throw new Error("No model requests expected");
  });
  await page.goto("/");
  const status = page.getByRole("status", { name: "本轮任务状态" });
  await expect(status).toContainText("达到步数上限");
  for (const [state, reason, label] of [
    ["completed", "turn_complete", "本轮已结束"], ["completed", "awaiting_user", "等待你补充"],
    ["completed", "partial_delivery", "部分材料已保留 · 回答未完成"],
    ["paused", "server_restart", "服务重启 · 已暂停"], ["failed", "model_error", "执行失败"],
    ["cancelled", "user_cancelled", "已停止"],
  ]) {
    await expect(page.locator(".agent-chat > header")).toContainText("已保存");
    fixture.publish("saved", { ...seed.latest_run!, status: state, stop_reason: reason, budget: { used: 9, limit: 10 },
      answer: "模型声称全部完成，同时预算已用尽。", can_continue: state === "paused" });
    await page.reload();
    await expect(status).toContainText(label);
    await expect(status).toContainText("执行步骤 9 / 10");
    await expect(status).not.toContainText("步数上限");
  }
});

test("active sessions cannot be renamed or deleted and report confirmed cancellation", async ({ page }) => {
  const seed = paused();
  seed.latest_run = { ...seed.latest_run!, status: "running", can_continue: false, answer: "" };
  const fixture = sessionFixture(seed);
  let cancelled = false;
  await page.route("**/api/**", async route => {
    if (await fixture.handle(route)) return;
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/cancel")) { cancelled = true; return route.fulfill({ json: {} }); }
    expect(path).toBe("/api/explore/agent/runs/old-run");
    return route.fulfill({ json: cancelled ? fixture.publish("saved", {
      ...seed.latest_run!, status: "cancelled", stop_reason: "user_cancelled", answer: "已有结果保留。",
    }) : seed.latest_run });
  });
  await page.goto("/");
  await expect(page.getByRole("status", { name: "本轮任务状态" })).toContainText("正在执行");
  await expect(page.getByRole("button", { name: "删除会话", exact: true })).toBeDisabled();
  await expect(page.getByRole("button", { name: "重命名会话", exact: true })).toBeDisabled();
  await page.getByRole("button", { name: "停止探索" }).click();
  await expect(page.getByRole("status", { name: "本轮任务状态" })).toContainText("已停止");
  await expect(page.getByRole("button", { name: "删除会话", exact: true })).toBeEnabled();
});
