import type { Repo } from "./contracts";
export * from "./contracts";
const base = import.meta.env.VITE_API_BASE_URL || "http://127.0.0.1:8787";
export class ExploreError extends Error {
  constructor(
    message: string,
    public status: number,
  ) {
    super(message);
  }
}
export async function fetchExplore<T>(
  path: string,
  body?: unknown,
  signal?: AbortSignal,
  timeoutMs = 0,
): Promise<T> {
  const response = await fetch(base + "/api/explore" + path, {
    cache: "no-store",
    method: body === undefined ? "GET" : "POST",
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal: timeoutMs
      ? AbortSignal.any([
          ...(signal ? [signal] : []),
          AbortSignal.timeout(timeoutMs),
        ])
      : signal,
  });
  if (!response.ok) {
    const detail = (await response.json().catch(() => ({}))).detail;
    throw new ExploreError(
      response.status === 404 && detail === "Not Found"
        ? `当前后端缺少此接口，请检查是否连接了旧服务（${base}），并核对 VITE_API_BASE_URL。`
        : typeof detail === "string" ? detail : `请求失败（HTTP ${response.status}）`,
      response.status,
    );
  }
  return response.json();
}
export const repoPath = (repo: Repo) =>
  "/repos/" + repo.name.split("/").map(encodeURIComponent).join("/");

export async function fetchExploreProgress<T>(path: string, body: unknown, signal: AbortSignal,
  progress: (value: T, message: string) => void): Promise<T> {
  const response = await fetch(base + "/api/explore" + path, {
    method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body), signal,
  });
  if (!response.ok) {
    const detail = (await response.json().catch(() => ({}))).detail;
    throw new ExploreError(typeof detail === "string" ? detail : `请求失败（HTTP ${response.status}）`, response.status);
  }
  if (!response.headers.get("content-type")?.includes("application/x-ndjson")) return response.json();
  const reader = response.body!.getReader(), decoder = new TextDecoder();
  let buffer = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      let end: number;
      while ((end = buffer.indexOf("\n")) >= 0) {
        const line = buffer.slice(0, end).trim(); buffer = buffer.slice(end + 1);
        if (!line) continue;
        const event = JSON.parse(line);
        if (event.kind === "error") throw new Error(event.message);
        if (event.kind === "result") return event.result;
        if (event.kind === "progress") progress(event.result, event.message);
      }
      if (done) throw new Error("分析连接中断，已完成的材料可复用，请重试。");
    }
  } finally { await reader.cancel().catch(() => {}); reader.releaseLock(); }
}
