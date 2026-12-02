import { test, expect, type Page } from "@playwright/test";
import { sessionFixture } from "./session-fixture";
import { DEFAULT_SESSION_UI, type ExplorerSession } from "../src/explorer/sessionTypes";

const code = 'const memory = { provider: "local", namespace: "' + "coding-agent-".repeat(16) + '" };\nconsole.log(memory);\n';
const answer = [
  "# 记忆机制对比", "", "这两个项目采用 **不同的记忆策略**，先看边界。", "",
  "## 核心区别", "", "1. **项目 A**：保存显式偏好。", "   - 使用 `memory.json`。", "2. 项目 B：检索历史对话。", "",
  "> README 只能说明声明能力，不等于已验证效果。", "",
  "- [x] 已读取 README", "- [ ] 尚未验证运行效果", "",
  "| 项目 | 记忆来源 | 更新方式 | 限制 |", "| :--- | :---: | ---: | --- |",
  "| A | 用户偏好 | 手动维护 | 需要用户确认 |", "| B | 对话摘要 | 自动提取 | 可能遗忘细节 |", "",
  "```typescript", code.trimEnd(), "```", "",
  "[项目材料](https://github.com/example/memory#readme)", "",
  "~~已确认的能力~~ 仍需核实。", "", "普通文本第一行\n普通文本第二行", "",
  "https://example.com/" + "very-long-path-".repeat(35),
].join("\n");

function seed(contents: string[] = [answer]): ExplorerSession {
  return { id: "markdown", title: "Markdown 阅读测试", revision: 0, updated_at: "2026-11-30",
    messages: contents.map((content, i) => ({ id: "answer-" + i, role: "assistant", content })),
    head_run_id: null, latest_run: null,
    view: { graph: null, atlas: null, ui: { ...DEFAULT_SESSION_UI } } };
}
async function setup(page: Page, contents?: string[]) {
  const fixture = sessionFixture(seed(contents));
  await page.route("**/api/**", async route => {
    if (await fixture.handle(route)) return;
    throw Error("Unexpected model/tool call: " + route.request().url());
  });
  await page.goto("/");
  await expect(page.locator(".chat-markdown")).toHaveCount(contents?.length ?? 1);
  return fixture;
}

for (const width of [1440, 390, 320]) {
  test("saved Markdown, code copy and bounded scrolling at " + width + "px", async ({ page, context }) => {
    await page.setViewportSize({ width, height: 1000 });
    await context.grantPermissions(["clipboard-read", "clipboard-write"]);
    const errors: string[] = [];
    page.on("pageerror", error => errors.push(error.message));
    const fixture = await setup(page);
    const md = page.locator(".chat-markdown");
    await expect(md.getByRole("heading", { name: "记忆机制对比", level: 1 })).toHaveCSS("font-size", "20px");
    await expect(md.getByRole("heading", { name: "核心区别", level: 2 })).toHaveCSS("font-size", "18px");
    await expect(md.locator("strong").first()).toHaveText("不同的记忆策略");
    await expect(md.locator("ol > li")).toHaveCount(2);
    await expect(md.locator("ol ul code")).toHaveText("memory.json");
    await expect(md.locator("blockquote")).toContainText("不等于已验证效果");
    await expect(md.getByRole("checkbox").first()).toBeChecked();
    await expect(md.getByRole("checkbox").first()).toBeDisabled();
    await expect(md.locator("del")).toHaveText("已确认的能力");
    await expect(md.getByRole("table").getByRole("row")).toHaveCount(3);
    const link = md.getByRole("link", { name: "项目材料", exact: true });
    await expect(link).toHaveAttribute("target", "_blank");
    await expect(link).toHaveAttribute("rel", /noopener noreferrer/);
    await expect(link).toHaveCSS("text-decoration-line", "underline");
    await expect(md.locator("pre code")).toHaveText(code);
    await md.getByRole("button", { name: "复制代码", exact: true }).click();
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(code);
    await expect(md.getByRole("button", { name: "已复制", exact: true })).toBeVisible();
    const geometry = await page.evaluate(() => {
      const log = document.querySelector(".agent-messages")!;
      const pre = document.querySelector(".chat-markdown pre")!;
      const table = document.querySelector(".chat-table-scroll")!;
      return { page: document.documentElement.scrollWidth, log: log.scrollWidth - log.clientWidth,
        pre: pre.scrollWidth - pre.clientWidth, table: table.scrollWidth - table.clientWidth };
    });
    expect(geometry.page).toBeLessThanOrEqual(width);
    expect(geometry.log).toBeLessThanOrEqual(1);
    expect(geometry.pre).toBeGreaterThan(50);
    expect(geometry.table).toBeGreaterThan(0);
    await page.locator(".agent-messages").evaluate(element => { element.scrollTop = 0; });
    await page.screenshot({ path: "test-results/markdown-" + width + ".png", fullPage: true });
    await page.reload();
    await expect(md.getByRole("heading", { name: "核心区别" })).toBeAttached();
    expect(fixture.sessions.get("markdown")!.messages[0].content).toBe(answer);
    expect(errors).toEqual([]);
  });
}

test("unsafe markup and URLs are inert, images are opt-in and footnotes are message-scoped", async ({ page }) => {
  const untrusted = [
    '[script link](javascript:alert%281%29)', '[encoded link](java&#x73;cript:alert%281%29)',
    '[data link](data:text/html;base64,PHNjcmlwdD4=)', '[relative link](/api/explore/agent/runs)',
    '<script>window.porosInjected = true</script>', '<iframe src="https://example.com/embed"></iframe>',
    '<img src="https://example.com/raw.png" onerror="window.porosInjected=true">',
    '![diagram](https://example.com/diagram.png)', '![bad image](javascript:alert%281%29)',
    '结论[^source]', '[^source]: [原文](https://github.com/example/memory)',
  ].join("\n\n");
  const thirdParty: string[] = [];
  await page.route("https://example.com/**", route => { thirdParty.push(route.request().url()); return route.abort(); });
  await setup(page, [untrusted, '第二条结论[^source]\n\n[^source]: 独立材料']);
  const md = page.locator(".chat-markdown");
  await expect(md.locator("script, iframe, img")).toHaveCount(0);
  for (const name of ["script link", "encoded link", "data link", "relative link", "bad image"])
    await expect(md.getByRole("link", { name, exact: true })).toHaveCount(0);
  await expect(md.getByRole("link", { name: "diagram", exact: true })).toHaveAttribute("href", "https://example.com/diagram.png");
  expect(thirdParty).toEqual([]);
  const references = await md.locator('sup a').evaluateAll(links => links.map(link => {
    const target = document.getElementById(link.getAttribute("href")!.slice(1));
    return { href: link.getAttribute("href"), sameMessage: target?.closest(".chat-markdown") === link.closest(".chat-markdown") };
  }));
  expect(references).toHaveLength(2);
  expect(references.every(reference => reference.sameMessage)).toBe(true);
  expect(new Set(references.map(reference => reference.href)).size).toBe(2);
});

test("clipboard denial leaves selectable code and a visible failure state", async ({ page }) => {
  await page.addInitScript(() => Object.defineProperty(navigator, "clipboard", { value: {
    writeText: async () => { throw new Error("Clipboard permission denied"); },
  } }));
  await setup(page);
  await page.getByRole("button", { name: "复制代码", exact: true }).click();
  await expect(page.locator(".chat-copy-status")).toHaveText("复制失败，请手动选择代码");
  await expect(page.locator(".chat-markdown pre code")).toHaveText(code);
});

test("new answers render immediately and follow-ups retain raw Markdown", async ({ page }) => {
  const fixture = sessionFixture(seed(["**已有回答**"]));
  const requests: { role: string; content: string }[][] = [];
  await page.route("**/api/**", async route => {
    if (await fixture.handle(route)) return;
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/explore/agent/runs") {
      const body = route.request().postDataJSON();
      requests.push(body.messages);
      fixture.sessions.get("markdown")!.messages.push(body.messages.at(-1));
      return route.fulfill({ json: { id: "md-run-" + requests.length } });
    }
    if (path.startsWith("/api/explore/agent/runs/")) return route.fulfill({ json: fixture.publish("markdown", {
      id: "md-run-" + requests.length, status: "completed", events: [], graph: null, atlas: null, answer, error: "",
    }) });
    throw Error("Unexpected request: " + path);
  });
  await page.goto("/");
  const input = page.getByRole("textbox", { name: "探索需求", exact: true });
  await input.fill("**比较**这两个项目");
  await input.press("Enter");
  await expect(page.locator(".chat-markdown h1")).toHaveCount(1);
  await expect(page.locator('[data-role="user"] strong')).toHaveText("比较");
  await input.fill("继续说明");
  await input.press("Enter");
  await expect(page.locator(".chat-markdown h1")).toHaveCount(2);
  expect(requests[1].map(message => message.content)).toEqual(["**已有回答**", "**比较**这两个项目", answer, "继续说明"]);
  await page.reload();
  await expect(page.locator(".chat-markdown h1")).toHaveCount(2);
});
