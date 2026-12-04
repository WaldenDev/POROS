import { ExploreError } from "../api";

export function isTransientPollError(error: unknown): boolean {
  if (error instanceof ExploreError) return error.status === 429 || error.status >= 500;
  return error instanceof TypeError || (error instanceof DOMException &&
    ["TimeoutError", "NetworkError", "AbortError"].includes(error.name));
}

export function waitForAgentPoll(signal: AbortSignal, delay: number): Promise<void> {
  if (signal.aborted) return Promise.resolve();
  return new Promise(resolve => {
    const done = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", done);
      window.removeEventListener("online", done);
      window.removeEventListener("focus", done);
      document.removeEventListener("visibilitychange", visible);
      resolve();
    };
    const visible = () => { if (document.visibilityState === "visible") done(); };
    const timer = setTimeout(done, delay);
    signal.addEventListener("abort", done, { once: true });
    window.addEventListener("online", done);
    window.addEventListener("focus", done);
    document.addEventListener("visibilitychange", visible);
  });
}
