import type { Page, Route } from "@playwright/test";
import type { ExplorerSession, AgentRun } from "../src/explorer/sessionTypes";
import { DEFAULT_SESSION_UI } from "../src/explorer/sessionTypes";

export function sessionFixture(seed?: ExplorerSession) {
  let sequence = 0;
  const sessions = new Map<string, ExplorerSession>();
  if (seed) sessions.set(seed.id, structuredClone(seed));
  function create(): ExplorerSession {
    const id = `session-${++sequence}`;
    const value: ExplorerSession = { id, title: "新探索", revision: 0, updated_at: "2026-11-26",
      messages: [], head_run_id: null, latest_run: null,
      view: { graph: null, atlas: null, ui: { ...DEFAULT_SESSION_UI } } };
    sessions.set(id, value); return value;
  }
  return { sessions, publish(sessionId: string, run: AgentRun) {
    const session = sessions.get(sessionId)!;
    session.latest_run = run; session.head_run_id = run.id;
    if (run.graph) { session.view.graph = run.graph; session.view.atlas = run.atlas; }
    if (run.answer) session.messages = [...session.messages.filter(m => m.id !== run.id + ":assistant"),
      { id: run.id + ":assistant", run_id: run.id, role: "assistant", content: run.answer }];
    session.revision++;
    return { ...run, session_id: sessionId, session_revision: session.revision };
  }, async handle(route: Route) {
    const path = new URL(route.request().url()).pathname;
    if (!path.startsWith("/api/explore/sessions")) return false;
    if (path === "/api/explore/sessions") {
      await route.fulfill({ json: route.request().method() === "POST" ? create() : {
        sessions: [...sessions.values()],
      } });
    } else {
      const id = path.split("/")[4];
      const session = sessions.get(id);
      if (!session) { await route.fulfill({ status: 404, json: { detail: "未找到此会话" } }); return true; }
      if (path.endsWith("/exploration")) {
        const branch = `${id}:main`, state = `${id}:current`;
        if (route.request().method() === "POST") {
          session.revision++;
          await route.fulfill({ json: session });
        } else await route.fulfill({ json: {
          branch_id: branch, home_branch_id: branch, state_id: state, head_state_id: state, at_head: true,
          branches: [{ id: branch, title: "项目探索", kind: "explore", origin: "native", source_state_id: null, head_state_id: state }],
          states: [{ id: state, branch_id: branch, label: "保存进度", projects: session.view.graph?.repos.length ?? 0,
            created_at: session.updated_at }], path: [state],
        } });
      } else if (path.includes("/states/")) {
        await route.fulfill({ json: { state_id: `${id}:current`, branch_id: `${id}:main`, label: "保存进度",
          messages: structuredClone(session.messages), view: structuredClone(session.view) } });
      } else if (path.endsWith("/manage")) {
        const body = route.request().postDataJSON();
        if (body.revision !== session.revision || ["running", "queued"].includes(session.latest_run?.status ?? "")) {
          await route.fulfill({ status: 409, json: { detail: "会话已有更新，请重新载入后再操作。" } });
        } else {
          if (body.action === "rename") session.title = body.title.trim();
          if (body.action === "delete") sessions.delete(id);
          session.revision++;
          await route.fulfill({ json: { id, revision: session.revision } });
        }
      } else if (path.endsWith("/view")) {
        const body = route.request().postDataJSON();
        if (body.revision !== session.revision) {
          await route.fulfill({ status: 409, json: { detail: "会话已有更新，未覆盖新内容。请重新载入会话。" } });
        } else {
          session.view = body.view; session.revision++;
          await route.fulfill({ json: { revision: session.revision } });
        }
      } else await route.fulfill({ json: session });
    }
    return true;
  } };
}

export async function openSavedSession(page: Page, title: string) {
  await page.getByRole("button", { name: "探索记录", exact: true }).click();
  await page.getByRole("navigation", { name: "已保存的探索" }).getByRole("button").filter({ hasText: title }).click();
  await page.getByRole("button", { name: "关闭探索记录", exact: true }).click();
}
