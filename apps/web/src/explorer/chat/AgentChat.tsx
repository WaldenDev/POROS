import { useEffect, useImperativeHandle, useRef, useState, type Ref } from "react";
import { Send, Square, MessageSquare, Star, Play, ScanSearch, ArrowLeft } from "lucide-react";
import { fetchExplore, type Repo } from "../api";
import { isTransientPollError, waitForAgentPoll } from "./agentPolling";
import { agentError, agentStatus } from "./agentStatus";
import SessionManager from "../history/SessionManager";
import AgentMetrics from "./AgentMetrics";
import ChatMarkdown from "./ChatMarkdown";
import DeepDiveCoverage from "../projects/DeepDiveCoverage";
import ChatSelection from "./ChatSelection";
import { MAX_SELECTION } from "../projects/selectionContext";
import type { useExplorer } from "../useExplorer";
import { STAR_PRESETS } from "../searchFilters";
import type { AgentRun, ChatMessage } from "../history/sessionTypes";
import type { ExplorerSessionController } from "../history/useExplorerSession";
import "./agent.css";

export type AgentChatHandle = { deepDive: () => void };

export default function AgentChat({ ex, onBusy, selectedNames, onRemoveSelected, onRestoreScope, session, ref, onRunStart, onDeepDiveResult, onRelations }: {
  ex: ReturnType<typeof useExplorer>; onBusy: (busy: boolean) => void; selectedNames: string[];
  session: ExplorerSessionController;
  ref?: Ref<AgentChatHandle>;
  onRunStart: (deepDive: boolean) => void;
  onDeepDiveResult: () => void;
  onRelations: (ids: string[]) => void;
  onRemoveSelected: (name: string) => void;
  onRestoreScope: (names: string[], repos?: Repo[]) => void;
}) {
  const research = session.initial?.exploration?.kind === "research";
  const latest = session.initial?.latest_run;
  const [messages, setMessages] = useState<ChatMessage[]>(() => {
    const restored = (session.initial?.messages ?? []).map(m => ({
      ...m, resumeId: latest && m.role === "assistant" && m.run_id === latest.id && latest.can_continue ? latest.id : undefined,
    }));
    if (latest?.mode === "deep_dive" && latest.can_continue && !restored.some(m => m.resumeId === latest.id)) {
      restored.push({ id: latest.id + ":assistant", run_id: latest.id, role: "assistant",
        content: latest.answer || latest.error || "深挖已暂停，已有材料保留。", resumeId: latest.id });
    }
    return restored;
  });
  const [draft, setDraft] = useState(session.ui.draft);
  const [busy, setBusy] = useState(false);
  const [events, setEvents] = useState<string[]>(latest?.events ?? []);
  const [error, setError] = useState(agentError(latest));
  const [starChoice, setStarChoice] = useState(session.ui.starChoice);
  const [budget, setBudget] = useState(latest?.budget ?? { used: 0, limit: 10 });
  const [runState, setRunState] = useState(latest ?? undefined);
  const [connection, setConnection] = useState<"online" | "reconnecting" | "unknown">("online");
  const [stopping, setStopping] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [submitFailed, setSubmitFailed] = useState(false);
  const inFlight = useRef(false);
  const id = useRef<string | null>(session.initial?.head_run_id ?? latest?.id ?? null);
  const activeId = useRef<string | null>(null);
  const controller = useRef<AbortController | null>(null);
  const apply = useRef(ex.acceptAgent); apply.current = ex.acceptAgent;
  const reveal = useRef(onDeepDiveResult); reveal.current = onDeepDiveResult;
  const revealedRun = useRef<string | null>(null);
  const observedRun = useRef(false);
  const runCoverage = runState?.deep_dive ?? runState?.atlas?.deep_dive;
  // History restores the displayed atlas, which can predate the latest chat run.
  const coverage = observedRun.current ? runCoverage ?? ex.atlas.result?.deep_dive : ex.atlas.result?.deep_dive ?? runCoverage;
  const isDeepDive = runState?.mode === "deep_dive";
  const modelAttempts = runState?.budget_unit === "model_calls" && runState.budget
    ? runState.budget.used : runState?.deep_dive?.model_attempts ?? runState?.atlas?.deep_dive?.model_attempts ?? coverage?.model_attempts ?? budget.used;
  const modelLimit = runState?.budget?.limit ?? runCoverage?.model_attempt_limit ?? 20;
  const locked = busy || ex.busy || ex.atlas.busy || session.managing;
  const restoreScope = useRef(onRestoreScope); restoreScope.current = onRestoreScope;
  useImperativeHandle(ref, () => ({ deepDive: () => { void send(undefined, true); } }));
  const history = useRef<HTMLDivElement>(null);
  useEffect(() => { history.current?.scrollTo(0, history.current.scrollHeight); }, [messages, events]);
  useEffect(() => { session.updateUI({ draft, starChoice }); }, [draft, starChoice, session.updateUI]);

  async function poll(runId: string, request: AbortController) {
    let signature = "";
    let failures = 0;
    for (;;) {
      let run: AgentRun;
      try {
        run = await fetchExplore<AgentRun>(`/agent/runs/${runId}`, undefined, request.signal, 15000);
      } catch (reason) {
        if (request.signal.aborted) return;
        if (!isTransientPollError(reason)) throw reason;
        failures++;
        setConnection("reconnecting");
        setError("连接暂时中断，正在自动重连；不会重复执行任务。");
        await waitForAgentPoll(request.signal, Math.min(10000, 1000 * 2 ** Math.min(failures - 1, 4)));
        if (request.signal.aborted) return;
        continue;
      }
      if (request.signal.aborted) return;
      if (run.session_id && run.session_id !== session.id) throw new Error("任务会话不匹配，未应用结果。");
      observedRun.current = true;
      if (run.mode === "deep_dive") onRunStart(true);
      if (failures) { failures = 0; setError(""); }
      setConnection("online"); setRunState(run);
      session.observeRun(run);
      setEvents(run.events);
      if (run.budget) setBudget(run.budget);
      const current = JSON.stringify([run.graph, run.atlas]);
      if ((run.graph || run.atlas) && signature !== current) {
        apply.current(run.graph, run.atlas, run.mode === "deep_dive"); signature = current;
      }
      if (run.mode === "deep_dive" && run.deep_dive?.scope)
        restoreScope.current(run.deep_dive.scope, run.graph?.repos);
      const terminal = ["completed", "paused", "failed", "cancelled"].includes(run.status);
      const revealKey = `${run.id}:${terminal ? "terminal" : "partial"}`;
      if (run.mode === "deep_dive" && revealedRun.current !== revealKey &&
          (run.atlas?.deep_dive || terminal)) {
        reveal.current(); revealedRun.current = revealKey;
      }
      if (terminal) {
        if (agentError(run)) setError(agentError(run));
        if (run.answer || run.error || run.can_continue) setMessages(old => [
          ...old.filter(m => !(m.role === "assistant" && m.run_id === run.id)),
          { id: run.id + ":assistant", run_id: run.id, role: "assistant",
            content: run.answer || run.error || "本轮已暂停，已有成果保留。",
            resumeId: run.can_continue ? run.id : undefined },
        ]);
        if (run.status === "cancelled") setError("已停止后续步骤。已发出的分析请求可能仍在后台完成。");
        void session.refreshList().catch(() => {});
        return;
      }
      await waitForAgentPoll(request.signal, 1000);
      if (request.signal.aborted) return;
    }
  }
  function finishPolling(request: AbortController) {
    if (controller.current === request) { inFlight.current = false; setBusy(false); onBusy(false); }
  }
  useEffect(() => {
    const terminalDeepDive = latest?.mode === "deep_dive" && ["completed", "paused", "failed", "cancelled"].includes(latest.status);
    if (latest?.atlas?.deep_dive || session.initial?.view.atlas?.deep_dive || terminalDeepDive) {
      reveal.current();
      if (latest) revealedRun.current = `${latest.id}:${["queued", "running"].includes(latest.status) ? "partial" : "terminal"}`;
    }
    if (latest && ["queued", "running"].includes(latest.status)) {
      onRunStart(latest.mode === "deep_dive");
      const request = new AbortController(); controller.current = request;
      activeId.current = latest.id; inFlight.current = true; setBusy(true); onBusy(true);
      void poll(latest.id, request).catch(reason => {
        if (!request.signal.aborted) { setConnection("unknown"); setError(reason instanceof Error ? reason.message : "连接中断，请重新载入会话。"); }
      }).finally(() => finishPolling(request));
    }
    return () => { controller.current?.abort(); controller.current = null; onBusy(false); };
  }, []);

  async function send(resumeId?: string, deepDive = false) {
    const continuingDeepDive = Boolean(resumeId && runState?.mode === "deep_dive");
    const deep = deepDive || continuingDeepDive;
    const text = resumeId ? "继续上一轮探索，复用已有成果。" : draft.trim() || (deepDive ? "探索这些项目值得借鉴的设计联系与关键差异" : "");
    if (deepDive && (selectedNames.length < 2 || selectedNames.length > MAX_SELECTION)) return;
    if (resumeId && (!runState?.can_continue || resumeId !== id.current)) return;
    if (!text || inFlight.current || busy || ex.busy || ex.atlas.busy || session.managing || session.error) return;
    inFlight.current = true; setBusy(true); onBusy(true); setError("");
    onRunStart(deep);
    setSubmitting(true); setSubmitFailed(false); setStopping(false); setConnection("online");
    const request = new AbortController(); controller.current = request; activeId.current = null;
    try {
      const revision = await session.flush();
      const stars = resumeId || deepDive || research ? undefined : starChoice === "auto" ? "Star 按需求" :
        Number(starChoice) === 0 ? "Star 不限" : `Star ≥ ${Number(starChoice).toLocaleString()}`;
      const next: ChatMessage[] = [...messages, { role: "user", content: text, stars }];
      const payload = deepDive ? {
        action: "deep_dive",
        messages: [{ role: "user", content: text }],
        repositories: selectedNames,
        session_id: session.id, session_revision: revision,
      } : {
        messages: next.slice(-15).map(({ role, content }) => ({ role, content })),
        session_id: session.id, session_revision: revision,
        previous_run_id: resumeId ?? id.current, resume: Boolean(resumeId),
        ...(!resumeId ? {
          filters: research || starChoice === "auto" ? undefined : { min_stars: Number(starChoice) },
          repositories: (selectedNames.length ? selectedNames : ex.data.repos.map(r => r.name)).slice(0, 12),
        } : {}),
      };
      const started = await fetchExplore<{ id: string; session_id: string; budget?: AgentRun["budget"] }>("/agent/runs", payload, request.signal, 15000);
      if (request.signal.aborted) return;
      if (started.session_id && started.session_id !== session.id) throw new Error("任务会话不匹配，未应用结果。");
      id.current = started.id; activeId.current = started.id;
      observedRun.current = true;
      setSubmitting(false);
      const nextBudget = started.budget ?? { used: 0, limit: deep ? 20 : 10 };
      setRunState({ id: started.id, status: "queued", events: [], graph: null, atlas: null, answer: "", error: "",
        budget: nextBudget,
        ...(deep ? { mode: "deep_dive", budget_unit: "model_calls" } : {}) });
      setMessages(next.map(m => m.resumeId === resumeId && resumeId ? { ...m, continued: true } : m));
      if (!resumeId) setDraft("");
      setEvents([]); setBudget(nextBudget);
      await poll(started.id, request);
    } catch (reason) {
      if (!request.signal.aborted) {
        if (activeId.current) setConnection("unknown"); else setSubmitFailed(true);
        setError(reason instanceof Error ? reason.message : "连接失败，请重新载入会话。");
      }
    } finally { setSubmitting(false); finishPolling(request); }
  }
  async function stop() {
    if (!activeId.current) return;
    try {
      await fetchExplore(`/agent/runs/${activeId.current}/cancel`, {});
      setStopping(true);
      setEvents(old => [...old, "正在停止后续步骤，等待当前请求返回…"]);
    } catch { setError("停止请求未送达，请重试。"); }
  }
  const status = submitFailed ? { label: "提交未确认", tone: "warning" } : agentStatus(runState, connection, stopping, submitting);
  const backgroundCount = research ? session.initial?.exploration?.background_messages ?? 0 : 0;
  return <section className="agent-chat" aria-label="探索对话">
    <header><MessageSquare size={18} /><strong>{research ? "项目研究" : "项目探索"}</strong><span>{session.error ? "未保存" : session.saving || session.managing ? "保存中" : "已保存"}</span></header>
    <SessionManager session={session} busy={busy || ex.busy || ex.atlas.busy} />
    {research && <div className="workspace-context"><span>{session.initial?.exploration?.branch_title}</span>
      <button disabled={locked} onClick={() => void session.returnToExplore().catch(e => setError(e instanceof Error ? e.message : "返回失败"))}>
        <ArrowLeft size={16} />返回项目探索</button></div>}
    <div className="agent-task-status" role="status" aria-label="本轮任务状态" data-tone={status.tone}>
      <strong>{status.label}</strong>{runState && !submitting && <span>{isDeepDive
        ? `模型请求 ${modelAttempts}/${modelLimit}` : `执行步骤 ${budget.used} / ${budget.limit}`}</span>}
    </div>
    <div className="agent-messages" ref={history} role="log" aria-live="polite">
      {!messages.length && <p className="agent-welcome">这次想探索什么方向？</p>}
      {backgroundCount > 0 && <details className="research-background"><summary>探索背景 · {backgroundCount} 条消息</summary>
        {messages.slice(0, backgroundCount).map((message, index) => <article key={message.id ?? index} data-role={message.role}>
          <div className="agent-message-heading"><small>{message.role === "user" ? "你" : "POROS"}</small></div>
          <ChatMarkdown content={message.content} />
        </article>)}
      </details>}
      {messages.slice(backgroundCount).map((message, index) => <article key={message.id ?? index} data-role={message.role}>
        <div className="agent-message-heading"><small>{message.role === "user" ? "你" : "POROS"}</small>
          {message.stars && <span>{message.stars}</span>}</div><ChatMarkdown content={message.content} />
        {message.resumeId && <button className="agent-continue" type="button"
          disabled={busy || session.managing || ex.busy || ex.atlas.busy || message.continued || message.resumeId !== id.current}
          title={isDeepDive ? "复用已有材料继续深挖" : "沿用本轮筛选与已有成果，继续最多 10 步"}
          onClick={() => void send(message.resumeId)}><Play size={15} />{message.continued ? "已继续" : "继续探索"}</button>}
      </article>)}
      {!!events.length && <details className="agent-events" open={busy}>
        <summary>{busy ? events.at(-1) : "本轮执行记录"}</summary>
        <ol>{events.map((event, i) => <li key={i}>{event}</li>)}</ol>
      </details>}
      {!isDeepDive && <AgentMetrics run={runState} />}
      <DeepDiveCoverage result={coverage} atlas={ex.atlas.result} repos={ex.data.repos} onRelations={onRelations} />
    </div>
    {(error || session.error) && <p className="agent-error" role="alert">{error || session.error}</p>}
    <form onSubmit={event => { event.preventDefault(); void send(); }}>
      {!research && <div className="agent-parameters"><label><Star size={14} />最低 Star
        <select aria-label="对话最低 Star" value={starChoice} disabled={busy}
          onChange={event => setStarChoice(event.target.value)}>
          <option value="auto">按需求</option>
          {STAR_PRESETS.map(stars => <option value={stars} key={stars}>
            {stars === 0 ? "不限" : `≥ ${stars.toLocaleString()}`}</option>)}
        </select></label></div>}
      <ChatSelection names={selectedNames} locked={locked || research} fixed={research} onRemove={onRemoveSelected} />
      <textarea aria-label="探索需求" placeholder={selectedNames.length ? "想了解这些项目的什么？" : "例如：寻找有长期记忆的 coding agent，帮我整理它们的关系"}
        onKeyDown={event => {
          if (event.key !== "Enter" || event.shiftKey || event.ctrlKey || event.altKey || event.metaKey) return;
          // Safari can clear isComposing before the IME confirmation keydown.
          if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return;
          event.preventDefault();
          if (!event.repeat) event.currentTarget.form?.requestSubmit();
        }}
        maxLength={4000} rows={3} value={draft} onChange={e => setDraft(e.target.value)} disabled={busy || session.managing} />
      <footer>{selectedNames.length > 0 ? <span title={selectedNames.length < 2 ? "至少选择 2 个项目才能深挖关系" :
        locked ? "请等待当前任务结束或停止" : "按输入内容深挖选中项目；空白时探索设计联系与差异"}>
        <button className="chat-deep-dive" type="button" disabled={selectedNames.length < 2 || selectedNames.length > MAX_SELECTION || locked || Boolean(session.error)}
          onClick={() => void send(undefined, true)}><ScanSearch size={16} />{research && runState ? "继续深挖" : "开始深挖"}</button>
      </span> : <span>{isDeepDive ? `模型请求 ${modelAttempts}/${modelLimit}` : `每轮最多 ${budget.limit} 个执行步骤`}</span>}
        {busy ? <button type="button" disabled={!activeId.current || stopping} onClick={() => void stop()} title="停止后续步骤" aria-label="停止探索"><Square size={17} /></button>
          : <button disabled={!draft.trim() || session.managing || ex.busy || ex.atlas.busy || Boolean(session.error)} title="发送需求" aria-label="发送需求"><Send size={18} /></button>}
      </footer>
    </form>
  </section>;
}
