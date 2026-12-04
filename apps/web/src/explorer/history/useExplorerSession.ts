import { useCallback, useEffect, useRef, useState } from "react";
import { fetchExplore } from "../api";
import type { useExplorer } from "../useExplorer";
import { DEFAULT_SESSION_UI, type AgentRun, type ExplorerSession, type SessionSummary, type SessionUI, type SessionView, type StatePreview } from "./sessionTypes";

const KEY = "poros-active-session";

export function useExplorerSession(ex: ReturnType<typeof useExplorer>, agentBusy: boolean) {
  const [initial, setInitial] = useState<ExplorerSession | null>(null);
  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [managing, setManaging] = useState(false);
  const [ui, setUI] = useState<SessionUI>({ ...DEFAULT_SESSION_UI });
  const [ready, setReady] = useState(false), [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [generation, setGeneration] = useState(0);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [preview, setPreview] = useState<StatePreview | null>(null);
  const previewRef = useRef<StatePreview | null>(null);
  const searchEpoch = useRef(ex.searchEpoch); searchEpoch.current = ex.searchEpoch;
  const savedSearchEpoch = useRef(ex.searchEpoch);
  const id = useRef<string | null>(null), revision = useRef(0);
  const saved = useRef("");
  const failed = useRef(false);
  const write = useRef<Promise<void> | null>(null);
  const bootstrap = useRef<Promise<ExplorerSession> | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const apply = useRef(ex.acceptAgent); apply.current = ex.acceptAgent;
  const busy = ex.busy || ex.atlas.busy || agentBusy || managing;
  const syncState = useRef({ busy, ready }); syncState.current = { busy, ready };
  const syncing = useRef(false);
  const loading = useRef(false);
  const { atlas: _atlas, ...data } = ex.data;
  const view: SessionView = { graph: { ...data, query: ex.query, filters: ex.filters,
    repos: data.repos.map(({ understanding: _understanding, ...repo }) => repo) }, atlas: ex.atlas.result ?? null, ui };
  const current = useRef(view); current.current = view;
  const fingerprint = JSON.stringify(view);

  const refreshList = useCallback(async () => {
    const result = await fetchExplore<{ sessions: SessionSummary[] }>("/sessions", undefined, undefined, 15000);
    setSessions(result.sessions);
    return result.sessions;
  }, []);

  const flush = useCallback(async () => {
    if (timer.current) clearTimeout(timer.current);
    while (write.current) await write.current;
    if (previewRef.current) return revision.current;
    if (failed.current) throw new Error("会话尚未保存，请重新载入后再操作。");
    const target = id.current;
    const value = current.current;
    const signature = JSON.stringify(value);
    const epoch = searchEpoch.current;
    if (!target || (signature === saved.current && epoch === savedSearchEpoch.current)) return revision.current;
    setSaving(true);
    const task = (async () => {
      try {
        const result = await fetchExplore<{ revision: number; exploration?: ExplorerSession["exploration"] }>(`/sessions/${target}/view`,
          { revision: revision.current, view: value, replace_candidates: epoch !== savedSearchEpoch.current }, undefined, 15000);
        if (id.current === target) { revision.current = result.revision; saved.current = signature;
          savedSearchEpoch.current = epoch; setError("");
          if (result.exploration) setInitial(old => old ? { ...old, exploration: result.exploration, revision: result.revision } : old);
        }
      } catch (reason) {
        failed.current = true;
        setError(reason instanceof Error ? reason.message : "会话保存失败，请重新载入。");
        throw reason;
      } finally { setSaving(false); }
    })();
    write.current = task;
    try { await task; } finally { if (write.current === task) write.current = null; }
    return revision.current;
  }, []);

  const adopt = useCallback((value: ExplorerSession) => {
    previewRef.current = null; setPreview(null);
    id.current = value.id; revision.current = value.revision; failed.current = false;
    const preferences = { ...DEFAULT_SESSION_UI, ...value.view.ui };
    const graph = value.view.graph ?? { repos: [], edges: [], warnings: [] };
    apply.current(graph, value.view.atlas);
    setUI(preferences); setInitial(value); setGeneration(v => v + 1); setError("");
    saved.current = JSON.stringify({ graph, atlas: value.view.atlas, ui: preferences });
    try { localStorage.setItem(KEY, value.id); } catch { /* SQLite remains authoritative. */ }
    setReady(true);
    savedSearchEpoch.current = searchEpoch.current;
  }, []);

  const load = useCallback(async (target?: string, fresh = false, discard = false) => {
    if (loading.current) return;
    loading.current = true;
    setManaging(true);
    try {
      if (id.current && !discard) await flush();
      if (timer.current) clearTimeout(timer.current);
      setReady(false);
      const value = fresh ? await fetchExplore<ExplorerSession>("/sessions", {}, undefined, 15000)
        : await fetchExplore<ExplorerSession>(`/sessions/${target ?? id.current}`, undefined, undefined, 15000);
      adopt(value); await refreshList();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "会话读取失败");
      setReady(Boolean(id.current));
    } finally { loading.current = false; setManaging(false); }
  }, [adopt, flush, refreshList]);

  const manage = async (action: "rename" | "delete", title?: string) => {
    if (loading.current || syncState.current.busy) return;
    loading.current = true; setManaging(true);
    try {
      await flush();
      const target = id.current;
      const version = revision.current;
      if (!target || version === undefined) return;
      const result = await fetchExplore<{ revision: number }>(`/sessions/${target}/manage`,
        { action, title, revision: version }, undefined, 15000);
      if (action === "rename") {
        revision.current = result.revision;
        setInitial(old => old ? { ...old, title: title!.trim(), revision: result.revision } : old);
        await refreshList();
      } else {
        id.current = null; setInitial(null); setReady(false);
        try { localStorage.removeItem(KEY); } catch { /* Bootstrap checks IDs against server history. */ }
        const list = await refreshList();
        const next = list[0] ? await fetchExplore<ExplorerSession>(`/sessions/${list[0].id}`)
          : await fetchExplore<ExplorerSession>("/sessions", {});
        adopt(next); await refreshList();
      }
    } catch (reason) {
      if (!id.current) setError("会话已永久删除，但下一会话载入失败。请重新连接。");
      throw reason;
    } finally { loading.current = false; setManaging(false); }
  };

  const restoreGraph = async (versionId: number) => {
    if (loading.current || syncState.current.busy) return;
    loading.current = true; setManaging(true);
    try {
      const version = await flush();
      if (!id.current || version === undefined) return;
      const value = await fetchExplore<ExplorerSession>(`/sessions/${id.current}/graph-history/restore`,
        { revision: version, version_id: versionId }, undefined, 15000);
      adopt(value); await refreshList();
    } finally { loading.current = false; setManaging(false); }
  };

  const navigate = async (action: "checkout" | "fork" | "rename" | "open" | "research", options: { state_id?: string; branch_id?: string; title?: string; repositories?: string[] } = {}) => {
    if (loading.current || syncState.current.busy) return;
    loading.current = true; setManaging(true);
    try {
      const version = await flush();
      if (!id.current || version === undefined) return;
      const value = await fetchExplore<ExplorerSession>(`/sessions/${id.current}/exploration`,
        { revision: version, action, ...options }, undefined, 15000);
      adopt(value); await refreshList();
    } finally { loading.current = false; setManaging(false); }
  };

  const previewState = async (stateId: string) => {
    if (loading.current || syncState.current.busy) return;
    loading.current = true; setManaging(true);
    try {
      await flush();
      const value = await fetchExplore<StatePreview>(`/sessions/${id.current}/states/${stateId}`, undefined, undefined, 15000);
      previewRef.current = value; setPreview(value);
      apply.current(value.view.graph ?? { repos: [], edges: [], warnings: [] }, value.view.atlas);
      setUI({ ...DEFAULT_SESSION_UI, ...value.view.ui, selected_ids: [] });
      setGeneration(v => v + 1); setError("");
    } finally { loading.current = false; setManaging(false); }
  };

  useEffect(() => {
    let cancelled = false;
    if (!bootstrap.current) bootstrap.current = (async () => {
        const list = await refreshList();
        let previous: string | null = null;
        try { previous = localStorage.getItem(KEY); } catch { /* Use the latest server session. */ }
        const target = list.find(s => s.id === previous)?.id ?? list[0]?.id;
        const value = target ? await fetchExplore<ExplorerSession>(`/sessions/${target}`, undefined, undefined, 15000)
          : await fetchExplore<ExplorerSession>("/sessions", {}, undefined, 15000);
        if (!target) await refreshList();
        return value;
    })();
    void bootstrap.current.then(value => { if (!cancelled) adopt(value); }).catch(reason => {
      if (!cancelled) setError(reason instanceof Error ? reason.message : "无法恢复会话");
    });
    return () => { cancelled = true; if (timer.current) clearTimeout(timer.current); };
  }, [adopt, refreshList]);

  useEffect(() => {
    let disposed = false;
    const sync = async () => {
      if (document.visibilityState !== "visible" || !syncState.current.ready || syncState.current.busy ||
          previewRef.current || syncing.current || loading.current || write.current || failed.current || !id.current) return;
      const signature = JSON.stringify(current.current);
      if (signature !== saved.current) return;
      const target = id.current, version = revision.current;
      syncing.current = true;
      try {
        const value = await fetchExplore<ExplorerSession>(`/sessions/${target}`, undefined, undefined, 15000);
        if (disposed || previewRef.current || id.current !== target || revision.current !== version || loading.current ||
            syncState.current.busy || write.current || failed.current ||
            JSON.stringify(current.current) !== signature) return;
        const newerRun = value.head_run_id !== initial?.head_run_id ||
          value.latest_run?.status !== initial?.latest_run?.status;
        if (value.revision > version || (value.revision === version && newerRun)) {
          adopt(value);
          void refreshList().catch(() => {});
        }
      } catch { /* A foreground check must not interrupt editing or discard local state. */ }
      finally { syncing.current = false; }
    };
    const check = () => { void sync(); };
    window.addEventListener("focus", check);
    window.addEventListener("online", check);
    document.addEventListener("visibilitychange", check);
    const interval = setInterval(check, 15000);
    return () => {
      disposed = true;
      clearInterval(interval);
      window.removeEventListener("focus", check);
      window.removeEventListener("online", check);
      document.removeEventListener("visibilitychange", check);
    };
  }, [initial, adopt, refreshList]);

  useEffect(() => {
    if (previewRef.current || !ready || busy || failed.current || (fingerprint === saved.current && searchEpoch.current === savedSearchEpoch.current)) return;
    timer.current = setTimeout(() => { void flush().catch(() => {}); }, 500);
    return () => { if (timer.current) clearTimeout(timer.current); };
  }, [fingerprint, ex.searchEpoch, busy, ready, flush]);

  useEffect(() => {
    const warn = (event: BeforeUnloadEvent) => {
      if (!previewRef.current && ready && !busy && JSON.stringify(current.current) !== saved.current) {
        event.preventDefault(); event.returnValue = "";
      }
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [ready, busy]);

  const updateUI = useCallback((patch: Partial<SessionUI>) => setUI(old => {
    const next = { ...old, ...patch };
    return JSON.stringify(next) === JSON.stringify(old) ? old : next;
  }), []);
  const observeRun = useCallback((run: AgentRun) => {
    if (run.session_revision !== undefined && (!run.session_id || run.session_id === id.current))
      revision.current = Math.max(revision.current, run.session_revision);
    if (run.exploration && (!run.session_id || run.session_id === id.current))
      setInitial(old => old ? { ...old, exploration: run.exploration, revision: revision.current } : old);
  }, []);

  return { id: initial?.id ?? null, initial, sessions, managing, restoreGraph, navigate, historyOpen, setHistoryOpen,
    preview, previewState, exitPreview: () => load(undefined, false, true),
    startResearch: (repositories: string[]) => navigate("research", { repositories, state_id: previewRef.current?.state_id }),
    returnToExplore: () => navigate("open", { branch_id: initial?.exploration?.home_branch_id }),
    rename: (title: string) => manage("rename", title), remove: () => manage("delete"),
    ui, ready, saving: !preview && (saving || (ready && fingerprint !== saved.current)), error, generation, updateUI,
    flush, observeRun, refreshList, open: (target: string) => load(target), create: () => load(undefined, true),
    reload: async () => {
      if (id.current) return load(undefined, false, true);
      try { const list = await refreshList(); await load(list[0]?.id, !list.length, true); }
      catch (reason) { setError(reason instanceof Error ? reason.message : "无法连接会话存储"); }
    },
    getRevision: () => revision.current };
}
export type ExplorerSessionController = ReturnType<typeof useExplorerSession>;
