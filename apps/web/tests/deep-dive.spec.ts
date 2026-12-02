import { test, expect, type Page } from "@playwright/test";
import type { Atlas, DeepDive, Fact, Repo, Result } from "../src/explorer/contracts";
import { DEFAULT_SESSION_UI, type AgentRun, type ExplorerSession } from "../src/explorer/sessionTypes";
import { sessionFixture, openSavedSession } from "./session-fixture";

const repos: Repo[] = Array.from({ length: 8 }, (_, i) => ({
  id: `repo-${i}`, name: `fixture/project-${i}`, url: `https://example.test/project-${i}`,
  description: `静态测试项目 ${i}`, stars: 1000, language: "TypeScript", topics: ["agent"],
  avatar: "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7",
}));
const graph: Result = { repos, query: "fixture", edges: [], warnings: [] };
const facts: Fact[] = Array.from({ length: 8 }, (_, i) => ({
  id: `fact-${i}`, repo_id: repos[i % 2].id, kind: "mechanism", claim: `代码事实 ${i}`,
  citation: { document_id: `doc-${i}`, kind: i === 6 ? "documentation" : i === 7 ? "readme" : "code",
    path: i === 6 ? "docs/integration.md" : i === 7 ? "README.md" : `src/very-long-module-name/implementation-${i}.ts`,
    commit: "abcdef0123456789abcdef0123456789abcdef0123", start_line: 10 + i, end_line: 20 + i,
    excerpt: `export const evidence${i} = true;`, snapshot_hash: "fixture",
    url: `https://example.test/blob/abcdef0123456789abcdef0123456789abcdef0123/file-${i}#L${10 + i}-L${20 + i}` },
}));
const coverage: DeepDive = { status: "partial", scope: repos.slice(0, 4).map(repo => repo.name),
  files_read: 9, model_attempts: 20, pairs: [
    { source: repos[0].id, target: repos[1].id, status: "supported", reason: "代码与文档提供依据" },
    { source: repos[0].id, target: repos[2].id, status: "insufficient", reason: "当前证据不足以判定" },
    { source: repos[0].id, target: repos[3].id, status: "unexamined", reason: "尚未分析" },
    { source: repos[1].id, target: repos[2].id, status: "failed", reason: "文件读取失败" },
    { source: repos[1].id, target: repos[3].id, status: "unexamined", reason: "本轮上限已到" },
    { source: repos[2].id, target: repos[3].id, status: "insufficient", reason: "未找到充分依据" },
  ] };
const initialCoverage: DeepDive = { ...coverage, files_read: 0, model_attempts: 3,
  pairs: coverage.pairs.map(pair => ({ ...pair, status: "unexamined", reason: "尚未分析" })) };
const atlas: Atlas = { id: "fixture-atlas", status: "partial", model: "static-fixture", created_at: "2026-12-01", checked_at: "2026-12-01",
  understandings: repos.map(repo => ({ repo_id: repo.id, name: repo.name, role: "library", facts: facts.filter(fact => fact.repo_id === repo.id),
    unknowns: [], snapshot_hash: "fixture", fetched_at: "2026-12-01" })),
  relations: [{ id: "relation-1", source: repos[0].id, target: repos[1].id, kind: "complements", claim: "存在待验证的互补关系",
    distinction: "未实测集成", basis: "inference", fact_ids: facts.map(fact => fact.id) }],
  warnings: [], deep_dive: coverage,
  metrics: { repositories: 8, facts: 8, relations: 1, model_calls: 20, cached_repositories: 0, map_cache_hit: false, elapsed_seconds: 1 } };

function seed(): ExplorerSession {
  return { id: "deep-fixture", title: "静态深挖测试", revision: 0, updated_at: "2026-12-01", messages: [], latest_run: null, head_run_id: null,
    view: { graph: structuredClone(graph), atlas: null, ui: { ...DEFAULT_SESSION_UI, showLinks: false, draft: "保留未发送草稿" } } };
}
function run(patch: Partial<AgentRun> = {}): AgentRun {
  return { id: "deep-run", session_id: "deep-fixture", mode: "deep_dive", budget_unit: "model_calls", status: "paused", stop_reason: "model_limit",
    can_continue: true, events: ["读取代码与文档"], graph, atlas, deep_dive: coverage,
    budget: { used: 20, limit: 20 }, answer: "深挖已保留部分材料。", error: "", ...patch };
}
async function mock(page: Page, initial = seed()) {
  const sessions = sessionFixture(initial);
  const state = { sessions, posts: [] as Record<string, any>[], business: [] as string[], polls: 0, cancels: 0, response: run(), transient: false, submitStatus: 200 };
  await page.route("**/api/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/graph-history")) return route.fulfill({ json: { versions: [], current_version_id: null } });
    if (await sessions.handle(route)) return;
    state.business.push(path);
    if (path === "/api/explore/agent/runs") {
      const body = route.request().postDataJSON();
      expect(body.session_id).toBe(initial.id);
      expect(body.session_revision).toBe(sessions.sessions.get(initial.id)!.revision);
      state.posts.push(body);
      if (state.submitStatus !== 200) return route.fulfill({ status: state.submitStatus, json: { detail: "模拟启动失败，请重试" } });
      return route.fulfill({ json: { id: state.response.id, session_id: initial.id } });
    }
    if (path.endsWith("/cancel")) {
      state.cancels++;
      state.response = run({ status: "cancelled", stop_reason: "user_cancelled" });
      return route.fulfill({ json: {} });
    }
    if (path.startsWith("/api/explore/agent/runs/")) {
      state.polls++;
      if (state.transient) return route.fulfill({ status: 503, json: { detail: "fixture disconnect" } });
      return route.fulfill({ json: sessions.publish(initial.id, structuredClone(state.response)) });
    }
    if (path.startsWith("/api/explore/repos/")) return route.fulfill({ json: repos.find(repo => path.endsWith(repo.name)) });
    await route.abort();
    throw new Error(`Unexpected API: ${path}`);
  });
  return state;
}
async function choose(page: Page, count: number) {
  await page.getByRole("button", { name: "多选", exact: true }).click();
  for (const repo of repos.slice(0, count)) await page.locator(".repo-index").getByRole("checkbox", { name: `选择 ${repo.name}`, exact: true }).check();
}
async function nonblankCanvas(page: Page) {
  const screenshot = await page.locator(".graph-scene canvas").screenshot();
  const colored = await page.evaluate(async encoded => {
    const image = new Image(); image.src = `data:image/png;base64,${encoded}`; await image.decode();
    const canvas = document.createElement("canvas"); canvas.width = image.width; canvas.height = image.height;
    const context = canvas.getContext("2d")!; context.drawImage(image, 0, 0);
    const pixels = context.getImageData(0, 0, canvas.width, canvas.height).data;
    let count = 0;
    for (let i = 0; i < pixels.length; i += 4)
      if (Math.max(pixels[i], pixels[i + 1], pixels[i + 2]) - Math.min(pixels[i], pixels[i + 1], pixels[i + 2]) > 20) count++;
    return count;
  }, screenshot.toString("base64"));
  expect(colored).toBeGreaterThan(100);
}

test("chat chips share selection, persist and never delete graph projects", async ({ page }) => {
  const state = await mock(page);
  await page.goto("/");
  const chips = page.getByRole("region", { name: "对话选集", exact: true });
  await expect(chips).toHaveCount(0);
  await choose(page, 3);
  await expect(chips.locator("li")).toHaveCount(3);
  await expect(chips.locator("li").first()).toHaveAttribute("title", repos[0].name);
  await chips.getByRole("button", { name: `移出讨论 ${repos[0].name}`, exact: true }).click();
  await expect(page.locator(".repo-index").getByRole("checkbox", { name: `选择 ${repos[0].name}`, exact: true })).not.toBeChecked();
  await expect(page.getByRole("region", { name: "项目选集", exact: true })).not.toContainText("project-0");
  await expect.poll(() => state.sessions.sessions.get("deep-fixture")!.view.ui.selected_ids).toEqual([repos[1].id, repos[2].id]);
  await page.reload();
  await expect(chips.locator("li")).toHaveCount(2);
  await page.getByRole("button", { name: `移出选集 ${repos[1].name}`, exact: true }).click();
  await expect(chips.locator("li")).toHaveCount(1);
  await expect(page.getByRole("button", { name: "开始深挖", exact: true })).toBeDisabled();
  await chips.getByRole("button").click();
  await expect(chips).toHaveCount(0);
  await expect(page.getByRole("button", { name: "开始深挖", exact: true })).toHaveCount(0);
  await expect(page.locator(".repo-index-row")).toHaveCount(8);
  expect(state.posts).toHaveLength(0);
});

test("legacy interrupted dive explains the failure on reload without a model request", async ({ page }) => {
  const initial = seed();
  initial.latest_run = run({ stop_reason: "deep_dive_error", budget: { used: 6, limit: 20 },
    error: "", answer: "尚未分析", deep_dive: initialCoverage });
  initial.head_run_id = initial.latest_run.id;
  initial.messages = [{ id: "deep-run:assistant", run_id: "deep-run", role: "assistant", content: "尚未分析" }];
  const state = await mock(page, initial);
  await page.goto("/");
  await expect(page.getByRole("alert")).toContainText("模型调用失败，深挖已中断");
  await expect(page.getByRole("alert")).toContainText("未分析不代表没有关系");
  await expect(page.getByRole("status", { name: "本轮任务状态" })).toContainText("深挖中断");
  await page.reload();
  await expect(page.getByRole("alert")).toContainText("模型调用失败");
  expect(state.posts).toHaveLength(0);
});

test("interrupted dive shows the provider cause and preserves a continuation", async ({ page }) => {
  const state = await mock(page);
  const error = "模型返回的消息内容为空（已尝试 3 次）；已有图谱和材料已保留。";
  state.response = run({ stop_reason: "deep_dive_error", budget: { used: 6, limit: 20 },
    deep_dive: initialCoverage, answer: `## 深挖中断\n\n${error}`, error });
  await page.goto("/"); await choose(page, 2);
  await page.getByRole("button", { name: "开始深挖", exact: true }).click();
  await expect(page.getByRole("alert")).toHaveText(error);
  await expect(page.locator('article[data-role="assistant"]')).toContainText("深挖中断");
  await expect(page.locator('article[data-role="assistant"]').getByRole("button", { name: /继续/ })).toBeEnabled();
  expect(state.posts).toHaveLength(1);
});

for (const width of [1440, 390]) {
  test(`selective design findings show insight and honest partial coverage at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 1000 });
    const report: DeepDive = { ...coverage, status: "complete", completion_basis: "selected_findings",
      summary: "两者的设计联系在于如何分配有限的上下文，而不是都能保存记忆。",
      open_questions: ["当历史增长时，索引如何保持紧凑？"], examined_pairs: 1, reused_facts: 87,
      files_read: 2, model_attempts: 6,
      pairs: coverage.pairs.map((pair, i) => ({ ...pair, status: i === 0 ? "supported" : "unexamined" })) };
    const result: Atlas = { ...structuredClone(atlas), status: "complete", deep_dive: report };
    result.relations[0].design_question = "有限上下文应该在哪里筛选？";
    result.relations[0].significance = "比较先给索引与先做门控的取舍，理解成本与召回控制分别落在哪一层。";
    const state = await mock(page);
    state.response = run({ status: "completed", stop_reason: "deep_dive_complete", can_continue: false,
      atlas: result, deep_dive: report, budget: { used: 6, limit: 20 }, answer: report.summary });
    await page.goto("/");
    await choose(page, 4);
    await page.getByRole("textbox", { name: "探索需求" }).fill("");
    await page.getByRole("button", { name: "开始深挖", exact: true }).click();
    await expect(page.getByRole("status", { name: "本轮任务状态" })).toContainText("本轮已结束");
    const details = page.getByLabel("深挖覆盖情况");
    await details.locator("summary").first().click();
    await expect(details).toContainText("本轮已交付");
    await expect(details).toContainText("未分析 5");
    await expect(details).toContainText("复用事实 87 · 补读文件 2");
    await expect(details.getByRole("button", { name: "查看关系" })).toHaveCount(1);
    await expect(details).toContainText("可继续探讨");
    await details.getByRole("button", { name: "查看关系" }).click();
    const dialog = page.getByRole("dialog", { name: "关系详情" });
    await expect(dialog).toContainText(result.relations[0].design_question!);
    await expect(dialog).toContainText(result.relations[0].significance!);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.screenshot({ path: testInfo.outputPath(`design-discovery-${width}.png`), fullPage: true });
    await page.getByRole("button", { name: "关闭关系详情" }).click();
    await nonblankCanvas(page);
    await page.reload();
    await expect(page.getByLabel("深挖覆盖情况")).toContainText("本轮已交付");
    expect(state.posts).toHaveLength(1);
  });
}

for (const entry of ["chat", "toolbar"]) {
  test(`${entry} deep dive submits focus once and locks every selection surface`, async ({ page }) => {
    const state = await mock(page);
    const scope = repos.slice(0, 2).map(repo => repo.name);
    state.response = run({ status: "running", can_continue: false, answer: "", atlas: null,
      deep_dive: { ...initialCoverage, scope }, budget: { used: 1, limit: 20 } });
    await page.goto("/"); await choose(page, 2);
    const input = page.getByRole("textbox", { name: "探索需求" });
    await input.fill("重点比较记忆更新与冲突处理");
    await page.getByRole("button", { name: entry === "chat" ? "开始深挖" : "深挖", exact: true }).click();
    await expect.poll(() => state.posts.length).toBe(1);
    expect(state.posts[0]).toMatchObject({ action: "deep_dive", repositories: scope,
      messages: [{ role: "user", content: "重点比较记忆更新与冲突处理" }] });
    await expect(input).toHaveValue("");
    const chips = page.getByRole("region", { name: "对话选集", exact: true });
    await expect(chips).toContainText("本轮已锁定");
    for (const button of await chips.getByRole("button").all()) await expect(button).toBeDisabled();
    for (const name of ["开始深挖", "深挖", "清空选集", `移出选集 ${repos[0].name}`])
      await expect(page.getByRole("button", { name, exact: true })).toBeDisabled();
    await expect(page.locator(".repo-index").getByRole("checkbox", { name: `选择 ${repos[2].name}`, exact: true })).toBeDisabled();
    await expect(page.getByRole("button", { name: "全景", exact: true })).toBeEnabled();
    await page.locator(".repo-index-row > button").first().click();
    await expect(page.getByRole("dialog")).toContainText(repos[0].name);
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "停止探索", exact: true }).click();
    await expect(page.getByRole("status", { name: "本轮任务状态" })).toContainText("已停止");
    await expect(chips.getByRole("button").first()).toBeEnabled();
    expect(state.posts).toHaveLength(1);
  });
}

test("failed deep-dive submission preserves focus and selection; retry uses same intent", async ({ page }) => {
  const state = await mock(page); state.submitStatus = 503;
  await page.goto("/"); await choose(page, 2);
  const input = page.getByRole("textbox", { name: "探索需求" });
  const button = page.getByRole("button", { name: "开始深挖", exact: true });
  await input.fill("只比较本地存储方式"); await button.click();
  await expect(page.getByRole("alert")).toContainText("模拟启动失败");
  await expect(input).toHaveValue("只比较本地存储方式");
  await expect(page.getByRole("region", { name: "对话选集", exact: true }).locator("li")).toHaveCount(2);
  await expect(button).toBeEnabled();
  state.submitStatus = 200;
  await button.click();
  await expect.poll(() => state.posts.length).toBe(2);
  expect(state.posts[1].messages).toEqual(state.posts[0].messages);
  await expect(input).toHaveValue("");
});

test("Enter remains normal chat with selected context, not forced deep dive", async ({ page }) => {
  const state = await mock(page);
  state.response = run({ mode: "chat", budget_unit: "steps", status: "completed", can_continue: false, atlas: null,
    deep_dive: undefined, answer: "已有材料中的比较", budget: { used: 1, limit: 10 } });
  await page.goto("/"); await choose(page, 2);
  const input = page.getByRole("textbox", { name: "探索需求" });
  await input.fill("它们都能本地使用吗？"); await input.press("Enter");
  await expect.poll(() => state.posts.length).toBe(1);
  expect(state.posts[0].action).toBeUndefined();
  expect(state.posts[0].repositories).toEqual(repos.slice(0, 2).map(repo => repo.name));
  await expect(page.getByRole("log")).toContainText("已有材料中的比较");
});

test("continuation restores the original server scope instead of new selection", async ({ page }) => {
  const initial = seed();
  initial.latest_run = run({ deep_dive: { ...coverage, scope: repos.slice(0, 2).map(repo => repo.name) } });
  initial.head_run_id = "deep-run"; initial.messages = [{ role: "assistant", run_id: "deep-run", content: "已有进展" }];
  initial.view.ui.selected_ids = repos.slice(2, 5).map(repo => repo.id);
  const state = await mock(page, initial);
  state.response = run({ id: "continued-scope", status: "running", can_continue: false,
    deep_dive: { ...initialCoverage, scope: repos.slice(0, 2).map(repo => repo.name) }, answer: "" });
  await page.goto("/");
  await page.getByRole("button", { name: "继续探索", exact: true }).click();
  const chips = page.getByRole("region", { name: "对话选集", exact: true });
  await expect(chips.locator("li")).toHaveCount(2);
  await expect(chips).toContainText("project-0"); await expect(chips).not.toContainText("project-2");
  expect(state.posts[0]).toMatchObject({ resume: true, previous_run_id: "deep-run" });
  expect(state.posts[0].repositories).toBeUndefined();
  await expect(page.getByRole("textbox", { name: "探索需求" })).toHaveValue("保留未发送草稿");
});

for (const width of [1440, 390, 320]) {
  test(`seven long-name chips wrap without covering controls at ${width}px`, async ({ page }, info) => {
    await page.setViewportSize({ width, height: 1000 });
    const initial = seed();
    initial.view.graph!.repos = repos.map((repo, i) => ({ ...repo, name: `owner-${i}/long-project-name-with-persistent-memory` }));
    initial.view.ui.selected_ids = repos.slice(0, 7).map(repo => repo.id);
    await mock(page, initial); await page.goto("/");
    const chips = page.getByRole("region", { name: "对话选集", exact: true });
    await expect(chips.locator("li")).toHaveCount(7);
    await expect(chips.locator("li").first()).toHaveAttribute("title", initial.view.graph!.repos[0].name);
    await expect(page.getByRole("button", { name: "开始深挖", exact: true })).toBeEnabled();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    expect(await chips.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true);
    expect(await page.locator(".agent-chat").evaluate(node => {
      const input = node.querySelector("textarea")!.getBoundingClientRect();
      const tags = node.querySelector(".chat-selection")!.getBoundingClientRect();
      const footer = node.querySelector("form footer")!.getBoundingClientRect();
      return tags.bottom <= input.top && input.bottom <= footer.top && footer.bottom <= node.getBoundingClientRect().bottom;
    })).toBe(true);
    await nonblankCanvas(page);
    await page.screenshot({ path: info.outputPath(`chat-selection-${width}.png`), fullPage: true });
  });
}

for (const width of [1440, 390]) {
  test(`selection starts directly; partial delivery preserves canvas and citations at ${width}px`, async ({ page }, info) => {
    await page.setViewportSize({ width, height: 1000 });
    const errors: string[] = []; page.on("pageerror", error => errors.push(error.message));
    const state = await mock(page);
    state.response = run({ status: "running", can_continue: false, graph: null, atlas: null,
      deep_dive: { ...initialCoverage, model_attempts: 2 }, answer: "", budget: { used: 3, limit: 20 } });
    await page.goto("/");
    await choose(page, 1);
    const button = page.getByRole("button", { name: "深挖", exact: true });
    await expect(button).toBeDisabled();
    await expect(button.locator("..")).toHaveAttribute("title", /至少选择 2/);
    for (const repo of repos.slice(1, 4)) await page.locator(".repo-index").getByRole("checkbox", { name: `选择 ${repo.name}`, exact: true }).check();
    await expect(page.locator(".graph-scene canvas")).toBeVisible();
    const canvas = await page.locator(".graph-scene canvas").elementHandle();
    await page.getByRole("textbox", { name: "探索需求" }).fill("");
    await button.click();
    await expect.poll(() => state.posts.length).toBe(1);
    expect(state.posts[0]).toEqual({ action: "deep_dive", messages: [{ role: "user", content: "探索这些项目值得借鉴的设计联系与关键差异" }],
      repositories: repos.slice(0, 4).map(repo => repo.name), session_id: "deep-fixture", session_revision: expect.any(Number) });
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await expect(page.getByRole("spinbutton")).toHaveCount(0);
    await expect(page.getByRole("status", { name: "本轮任务状态" })).toContainText("模型请求 3/20");
    await expect(page.locator(".graph-scene")).toHaveAttribute("data-show-topics", "false");
    await expect(page.locator(".graph-scene")).toHaveAttribute("data-show-links", "false");
    const initialSummary = page.getByLabel("深挖覆盖情况");
    await initialSummary.locator("summary").click();
    await expect(initialSummary.locator("li strong").first()).toHaveText(`${repos[0].name} / ${repos[1].name}`);
    await initialSummary.locator("summary").click();
    await expect(page.locator(".agent-chat")).not.toContainText("执行步骤");
    await expect(button).toBeDisabled();
    await expect(page.getByRole("button", { name: "全景", exact: true })).toBeEnabled();
    await page.locator(".repo-index-row > button").first().click();
    await expect(page.getByRole("dialog")).toContainText(repos[0].name);
    await page.keyboard.press("Escape");
    state.response = run({ status: "running", can_continue: false, answer: "" });
    await expect(page.locator(".graph-scene")).toHaveAttribute("data-show-topics", "true");
    await expect(page.locator(".graph-scene")).toHaveAttribute("data-show-links", "true");
    expect(await canvas!.evaluate(node => node === document.querySelector(".graph-scene canvas"))).toBe(true);
    state.response = run();
    await expect(page.getByRole("status", { name: "本轮任务状态" })).toContainText("达到模型请求上限");
    await expect(page.getByRole("status", { name: "本轮任务状态" })).toContainText("模型请求 20/20");
    await expect(page.getByRole("textbox", { name: "探索需求" })).toHaveValue("");
    const summary = page.getByLabel("深挖覆盖情况");
    await summary.locator("summary").click();
    await expect(summary).toContainText("未分析 2 · 失败 1 · 证据不足 2 · 已有关系 1");
    await expect(summary).toContainText("未连线不代表没有关系");
    await expect(summary).toContainText("已读文件 9");
    await expect(summary.locator("li")).toHaveCount(6);
    await expect(summary.locator("li strong")).toHaveText(coverage.pairs.map(pair =>
      `${repos.find(repo => repo.id === pair.source)!.name} / ${repos.find(repo => repo.id === pair.target)!.name}`));
    await expect(summary).not.toContainText("repo-0");
    await summary.locator("li").first().scrollIntoViewIfNeeded();
    await nonblankCanvas(page);
    await page.screenshot({ path: info.outputPath(`deep-dive-${width}.png`), fullPage: true });
    await page.locator(".repo-index-row > button").first().click();
    const evidence = page.locator(".knowledge-relation .atlas-evidence");
    await expect(evidence.locator("summary")).toHaveText("查看原文 · 8");
    await evidence.locator("summary").click();
    await expect(evidence.locator("a")).toHaveCount(8);
    for (const fact of facts) {
      const citation = evidence.getByRole("link", { name: new RegExp(fact.citation.path!.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")) });
      await expect(citation).toHaveAttribute("href", fact.citation.url);
      await expect(citation).toContainText(fact.citation.commit!);
      await expect(citation).toContainText(`L${fact.citation.start_line}-L${fact.citation.end_line}`);
    }
    await page.screenshot({ path: info.outputPath(`citations-${width}.png`), fullPage: true });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    expect(await page.getByRole("dialog").evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true);
    expect(errors).toEqual([]);
  });
}

test("seven-project limit remains enforced", async ({ page }) => {
  const state = await mock(page);
  await page.goto("/"); await choose(page, 7);
  await expect(page.locator(".repo-index").getByRole("checkbox", { name: `选择 ${repos[7].name}`, exact: true })).toBeDisabled();
  await page.getByRole("button", { name: "深挖", exact: true }).click();
  await expect.poll(() => state.posts.length).toBe(1);
  expect(state.posts[0].repositories).toHaveLength(7);
});

test("stop checkpoint resumes through the same agent API without changing scope", async ({ page }) => {
  const state = await mock(page);
  state.response = run({ status: "running", can_continue: false, answer: "" });
  await page.goto("/"); await choose(page, 2);
  await page.getByRole("button", { name: "深挖", exact: true }).click();
  await page.getByRole("button", { name: "停止探索", exact: true }).click();
  await expect(page.getByRole("status", { name: "本轮任务状态" })).toContainText("已停止");
  expect(state.cancels).toBe(1);
  state.response = run({ id: "continued", status: "completed", can_continue: false, answer: "复用材料继续完成", deep_dive: { ...coverage, status: "complete", model_attempts: 4 }, budget: { used: 4, limit: 20 } });
  await page.getByRole("button", { name: "清空选集", exact: true }).click();
  await page.getByRole("button", { name: "继续探索", exact: true }).click();
  await expect(page.getByRole("log")).toContainText("复用材料继续完成");
  expect(state.posts).toHaveLength(2);
  expect(state.posts[1]).toMatchObject({ resume: true, previous_run_id: "deep-run", session_id: "deep-fixture" });
  for (const key of ["action", "repositories", "filters", "budget"]) expect(state.posts[1][key]).toBeUndefined();
  await expect(page.getByRole("status", { name: "本轮任务状态" })).toContainText("模型请求 4/20");
  await expect(page.getByRole("button", { name: "继续探索", exact: true })).toHaveCount(0);
});

for (const status of ["paused", "cancelled", "running"] as const) {
  test(`restores ${status} deep dive without resubmitting and isolates sessions`, async ({ page }) => {
    const initial = seed();
    initial.latest_run = run({ status, stop_reason: "deep_dive_error", can_continue: status !== "running" });
    initial.head_run_id = "deep-run"; initial.view.atlas = atlas;
    initial.messages = [{ role: "assistant", run_id: "deep-run", content: "已有材料保留" }];
    const state = await mock(page, initial);
    state.response = initial.latest_run;
    await page.goto("/");
    await expect(page.getByLabel("深挖覆盖情况")).toBeVisible();
    await expect(page.locator(".graph-scene")).toHaveAttribute("data-show-links", "true");
    await page.reload();
    await expect(page.getByLabel("深挖覆盖情况")).toBeVisible();
    expect(state.posts).toHaveLength(0);
    if (status === "running") {
      await expect.poll(() => state.polls).toBeGreaterThanOrEqual(2);
      state.transient = true;
      await expect(page.getByRole("status", { name: "本轮任务状态" })).toContainText("正在重连");
      state.transient = false; state.response = run();
    }
    await expect(page.getByRole("button", { name: "继续探索", exact: true })).toBeEnabled();
    await page.getByRole("button", { name: "新建会话", exact: true }).click();
    await expect(page.getByLabel("深挖覆盖情况")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "继续探索", exact: true })).toHaveCount(0);
    await openSavedSession(page, initial.title);
    await expect(page.getByLabel("深挖覆盖情况")).toBeVisible();
    expect(state.posts).toHaveLength(0);
  });
}

test("atlas-only history restores cached coverage; can_continue false offers no resume", async ({ page }) => {
  const initial = seed(); initial.view.atlas = { ...atlas, deep_dive: { ...coverage, cached: true } };
  initial.view.graph = { ...graph, repos: repos.slice(0, 1) };
  await mock(page, initial);
  await page.goto("/");
  await expect(page.getByLabel("深挖覆盖情况")).toContainText("缓存");
  await page.getByLabel("深挖覆盖情况").locator("summary").click();
  await expect(page.getByLabel("深挖覆盖情况").locator("li strong").first()).toHaveText(`${repos[0].name} / ${repos[1].name}`);
  await expect(page.getByRole("button", { name: "继续探索", exact: true })).toHaveCount(0);
  await expect(page.locator(".graph-scene")).toHaveAttribute("data-show-topics", "true");
});

test("restored unexamined report waits for atlas delivery or a terminal run before revealing", async ({ page }) => {
  const initial = seed();
  initial.latest_run = run({ status: "running", graph: null, atlas: null, deep_dive: initialCoverage,
    can_continue: false, answer: "", budget: { used: 3, limit: 20 } });
  initial.head_run_id = "deep-run";
  const state = await mock(page, initial); state.response = initial.latest_run;
  await page.goto("/");
  await expect.poll(() => state.polls).toBeGreaterThan(0);
  await expect(page.getByRole("status", { name: "本轮任务状态" })).toContainText("模型请求 3/20");
  await expect(page.locator(".graph-scene")).toHaveAttribute("data-show-topics", "false");
  await expect(page.locator(".graph-scene")).toHaveAttribute("data-show-links", "false");
  await page.reload();
  await expect.poll(() => state.polls).toBeGreaterThan(1);
  await expect(page.locator(".graph-scene")).toHaveAttribute("data-show-topics", "false");
  await expect(page.locator(".graph-scene")).toHaveAttribute("data-show-links", "false");
  state.response = { ...initial.latest_run, status: "paused", can_continue: true, answer: "本轮未交付新 Atlas" };
  await expect(page.getByRole("button", { name: "继续探索", exact: true })).toBeEnabled();
  await expect(page.locator(".graph-scene")).toHaveAttribute("data-show-topics", "true");
  await expect(page.locator(".graph-scene")).toHaveAttribute("data-show-links", "true");
  expect(state.posts).toHaveLength(0);
});

test("checkpoint without an assistant message still resumes; non-resumable cancellation does not", async ({ page }) => {
  const initial = seed(); initial.latest_run = run({ status: "cancelled", answer: "" }); initial.head_run_id = "deep-run";
  const state = await mock(page, initial);
  await page.goto("/");
  await expect(page.getByRole("button", { name: "继续探索", exact: true })).toBeEnabled();
  state.response = run({ id: "checkpoint-resumed", status: "cancelled", can_continue: false, answer: "无剩余检查点" });
  await page.getByRole("button", { name: "继续探索", exact: true }).click();
  await expect(page.getByRole("log")).toContainText("无剩余检查点");
  expect(state.posts[0].resume).toBe(true);
  await expect(page.getByRole("button", { name: "继续探索", exact: true })).toHaveCount(0);
});

test("natural-language deep dive preserves existing evidence while waiting for its atlas", async ({ page }) => {
  const initial = seed(); initial.view.atlas = { ...atlas, deep_dive: undefined };
  const state = await mock(page, initial);
  state.response = run({ status: "running", atlas: null, deep_dive: undefined, can_continue: false, answer: "", budget: { used: 5, limit: 20 } });
  await page.goto("/");
  await expect(page.locator(".graph-scene canvas")).toBeVisible();
  const canvas = await page.locator(".graph-scene canvas").elementHandle();
  await page.getByRole("textbox", { name: "探索需求" }).fill("深挖这些项目之间的关系");
  await page.getByRole("button", { name: "发送需求", exact: true }).click();
  await expect(page.getByRole("status", { name: "本轮任务状态" })).toContainText("模型请求 5/20");
  await page.locator(".repo-index-row > button").first().click();
  await expect(page.locator(".knowledge-relation")).toContainText("存在待验证的互补关系");
  await page.keyboard.press("Escape");
  expect(await canvas!.evaluate(node => node === document.querySelector(".graph-scene canvas"))).toBe(true);
  state.response = run({ status: "failed", can_continue: false, answer: "保留已有材料", error: "静态失败" });
  await expect(page.getByRole("status", { name: "本轮任务状态" })).toContainText("执行失败");
  await expect(page.locator(".graph-scene")).toHaveAttribute("data-show-links", "true");
  await expect(page.getByLabel("深挖覆盖情况")).toBeVisible();
  expect(state.posts[0].action).toBeUndefined();
});

test("foreign-session poll data is never applied", async ({ page }) => {
  const state = await mock(page);
  state.response = run({ session_id: "foreign", graph: { ...graph, repos: [] } });
  // Override only the run endpoint; no live network requests are allowed.
  await page.route("**/api/explore/agent/runs/deep-run", route => route.fulfill({ json: state.response }));
  await page.goto("/"); await choose(page, 2);
  await page.getByRole("button", { name: "深挖", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("任务会话不匹配");
  await expect(page.locator(".repo-index-row")).toHaveCount(8);
});

test("historical preview does not poll or expose continuation of the live deep dive", async ({ page }) => {
  const initial = seed(); initial.latest_run = run(); initial.head_run_id = "deep-run"; initial.view.atlas = atlas;
  const state = await mock(page, initial);
  await page.goto("/");
  await page.getByRole("button", { name: "探索记录", exact: true }).click();
  await page.getByText("历史记录 · 1", { exact: true }).click();
  await page.getByRole("button", { name: "预览 保存进度", exact: true }).click();
  await expect(page.getByRole("region", { name: "历史预览" })).toBeVisible();
  await expect(page.getByRole("button", { name: "继续探索", exact: true })).toHaveCount(0);
  await expect(page.getByRole("textbox", { name: "探索需求" })).toHaveCount(0);
  await page.getByRole("button", { name: "返回当前进度" }).click();
  await expect(page.getByLabel("深挖覆盖情况")).toBeVisible();
  await expect(page.getByRole("button", { name: "继续探索", exact: true })).toBeEnabled();
  expect(state.posts).toHaveLength(0);
});

function relationSeed(): ExplorerSession {
  const initial = seed();
  initial.view.graph!.repos = repos.map(repo => ({ ...repo, baseline_dossier_id: `baseline-${repo.id}` }));
  initial.view.atlas = structuredClone(atlas);
  initial.view.atlas.relations[0].pending_checks = ["仍需验证接口版本兼容性"];
  initial.view.atlas.relations[0].review = { method: "model", reason: "代码接口与文档交叉提供依据" };
  initial.view.ui.selected_ids = [repos[0].id];
  return initial;
}

for (const width of [1440, 390]) {
  test(`supported pair opens focused evidence despite baseline dossiers at ${width}px`, async ({ page }, info) => {
    await page.setViewportSize({ width, height: 1000 });
    const state = await mock(page, relationSeed());
    await page.goto("/");
    await expect(page.locator(".graph-scene canvas")).toBeVisible();
    const canvas = await page.locator(".graph-scene canvas").elementHandle();
    await page.getByRole("button", { name: "多选", exact: true }).click();
    const report = page.getByLabel("深挖覆盖情况");
    await report.locator("summary").click();
    await expect(report.getByRole("button", { name: "查看关系", exact: true })).toHaveCount(1);
    await report.getByRole("button", { name: "查看关系", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "关系详情", exact: true });
    await expect(dialog).toBeVisible();
    await expect(dialog.getByRole("heading")).toHaveText(`${repos[0].name} ↔ ${repos[1].name}`);
    await expect(dialog).toContainText("存在待验证的互补关系");
    await expect(dialog).toContainText("区别与边界：未实测集成");
    await expect(dialog).toContainText("仍需验证接口版本兼容性");
    await expect(dialog).toContainText("代码接口与文档交叉提供依据");
    await expect(dialog).not.toContainText("此前的专题分析与关系");
    await expect(dialog.locator(".atlas-evidence")).toHaveAttribute("open", "");
    await expect(dialog.locator("blockquote")).toHaveCount(8);
    await expect(dialog.locator(".evidence-owner").filter({ hasText: repos[0].name })).toHaveCount(4);
    await expect(dialog.locator(".evidence-owner").filter({ hasText: repos[1].name })).toHaveCount(4);
    for (const fact of facts) {
      const link = dialog.locator("a").filter({ hasText: fact.citation.path! });
      await expect(link).toHaveAttribute("href", fact.citation.url);
      await expect(link).toContainText(fact.citation.commit!);
      await expect(link).toContainText(`L${fact.citation.start_line}-L${fact.citation.end_line}`);
    }
    await expect(page.getByRole("dialog", { name: /^项目详情/ })).toHaveCount(0);
    await expect(page.locator(".selection-item")).toHaveCount(1);
    await expect(page.locator(".selection-inspect")).toHaveAttribute("aria-label", `查看 ${repos[0].name} 详情`);
    await page.screenshot({ path: info.outputPath(`relation-details-${width}.png`), fullPage: true });
    expect(await dialog.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
    expect(await canvas!.evaluate(node => node === document.querySelector(".graph-scene canvas"))).toBe(true);
    await page.getByRole("button", { name: "新建会话", exact: true }).click();
    await openSavedSession(page, "静态深挖测试");
    await expect(report).toBeVisible();
    await expect(dialog).toHaveCount(0);
    expect(state.business).toEqual([]);
  });
}

test("knowledge edge handler opens focused relations during selection without moving camera", async ({ page }) => {
  const state = await mock(page, relationSeed());
  // Only replace the WebGL library: GraphScene, link construction and click handler remain real.
  let reactUrl = "";
  // Reuse the exact imports served to GraphScene; Vite hashes differ by dependency.
  await page.route("**/src/explorer/GraphScene.tsx*", async route => {
    const response = await route.fetch();
    const source = await response.text();
    reactUrl = source.match(/["']([^"']*\/react\.js\?[^"']*)["']/)?.[1] ?? "";
    expect(reactUrl).not.toBe("");
    await route.fulfill({ response });
  });
  await page.route("**/node_modules/.vite/deps/react-force-graph-3d.js*", route => route.fulfill({
    contentType: "application/javascript", body: `
      import React from ${JSON.stringify(reactUrl)};
      import { PerspectiveCamera, Scene } from '/node_modules/.vite/deps/three.js';
      const { forwardRef, useEffect, useImperativeHandle, useRef } = React;
      export default forwardRef(function VisualGraph(props, ref) {
        const host = useRef(null);
        const camera = useRef(new PerspectiveCamera());
        const scene = useRef(new Scene());
        const moved = () => { if (host.current) host.current.dataset.cameraMoves = String(Number(host.current.dataset.cameraMoves || 0) + 1); };
        useImperativeHandle(ref, () => ({
          d3Force: () => ({ strength() {}, distance() {} }), d3ReheatSimulation() {},
          cameraPosition: moved, zoomToFit: moved, camera: () => camera.current,
          scene: () => scene.current, graph2ScreenCoords: () => ({ x: -100, y: -100 })
        }), []);
        useEffect(() => { props.onEngineStop?.(); }, []);
        return React.createElement('div', { ref: host, 'data-testid': 'visual-graph', 'data-camera-moves': '0',
          style: { width: props.width, height: props.height, boxSizing: 'border-box', paddingTop: '180px', overflow: 'hidden' } },
          props.graphData.links.map((link, index) => React.createElement('button', {
            key: index, type: 'button', 'aria-label': '测试关系连线', onClick: () => props.onLinkClick(link)
          }, String(link.source) + ' - ' + String(link.target))));
      });
    `,
  }));
  await page.goto("/");
  await page.getByRole("button", { name: "多选", exact: true }).click();
  const visual = page.getByTestId("visual-graph");
  await expect(visual.getByRole("button", { name: "测试关系连线" })).toHaveCount(1);
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const before = await visual.getAttribute("data-camera-moves");
  await visual.getByRole("button", { name: "测试关系连线" }).click();
  await expect(page.getByRole("dialog", { name: "关系详情", exact: true })).toContainText("存在待验证的互补关系");
  await expect(visual).toHaveAttribute("data-camera-moves", before!);
  await expect(page.locator(".selection-item")).toHaveCount(1);
  await expect(page.getByRole("dialog", { name: /^项目详情/ })).toHaveCount(0);
  await page.getByRole("button", { name: "关闭关系详情", exact: true }).click();
  await expect(visual).toHaveAttribute("data-camera-moves", before!);
  expect(state.business).toEqual([]);
});

test("focused relation IDs stay frozen and stale relations close on atlas replacement", async ({ page }) => {
  const initial = relationSeed();
  initial.latest_run = run({ status: "running", can_continue: false, answer: "", graph: initial.view.graph, atlas: initial.view.atlas });
  initial.head_run_id = "deep-run";
  const state = await mock(page, initial); state.response = initial.latest_run;
  await page.goto("/");
  await page.getByLabel("深挖覆盖情况").locator("summary").click();
  await page.getByRole("button", { name: "查看关系", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "关系详情", exact: true });
  await expect(dialog.locator(".knowledge-relation")).toHaveCount(1);
  const extra = { ...atlas.relations[0], id: "added-later", claim: "后来新增的关系" };
  state.response = { ...state.response, budget: { used: 4, limit: 20 }, atlas: { ...atlas, relations: [...atlas.relations, extra] } };
  await expect(page.getByRole("status", { name: "本轮任务状态" })).toContainText("模型请求 4/20");
  await expect(dialog.locator(".knowledge-relation")).toHaveCount(1);
  await expect(dialog).not.toContainText(extra.claim);
  state.response = { ...state.response, budget: { used: 5, limit: 20 }, atlas: { ...atlas, relations: [extra] } };
  await expect(dialog).toHaveCount(0);
  state.response = { ...state.response, budget: { used: 6, limit: 20 }, atlas, status: "completed" };
  await expect(page.getByRole("status", { name: "本轮任务状态" })).toContainText("模型请求 6/20");
  await expect(dialog).toHaveCount(0);
  expect(state.posts).toHaveLength(0);
});
