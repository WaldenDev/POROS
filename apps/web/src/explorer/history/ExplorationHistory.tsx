import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ArrowUpRight, ChevronDown, History, X, Archive, RefreshCw, ScanSearch, MessageSquare } from "lucide-react";
import { fetchExplore } from "../api";
import type { ExplorationBranch, ExplorationTree } from "./sessionTypes";
import type { ExplorerSessionController } from "./useExplorerSession";
import "./exploration-history.css";

export default function ExplorationHistory({ session, busy, title }: {
  session: ExplorerSessionController; busy: boolean; title: string;
}) {
  const [tree, setTree] = useState<ExplorationTree | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [retry, setRetry] = useState(0);
  const modal = useRef<HTMLDialogElement>(null);
  const acting = useRef(false);
  useEffect(() => {
    if (!session.historyOpen || busy || session.managing) return;
    let cancelled = false;
    setLoading(true);
    void (async () => {
      await session.flush();
      const value = await fetchExplore<ExplorationTree>(`/sessions/${session.id}/exploration`);
      if (!cancelled) { setTree(value); setError(""); }
    })().catch(e => { if (!cancelled) setError(e instanceof Error ? e.message : "记录读取失败"); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [session.id, session.historyOpen, session.managing, busy, retry]);
  useEffect(() => {
    if (session.historyOpen && !modal.current?.open) modal.current?.showModal();
    if (!session.historyOpen && modal.current?.open) modal.current?.close();
  }, [session.historyOpen]);
  const blocked = busy || session.managing || loading;
  async function perform(action: () => Promise<unknown>, close = true) {
    if (acting.current || blocked) return;
    acting.current = true; setError("");
    try { await action(); if (close) session.setHistoryOpen(false); }
    catch (e) { setError(e instanceof Error ? e.message : "载入失败"); }
    finally { acting.current = false; }
  }
  const timestamp = (time: string) => new Date(time).toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
  function record(branch: ExplorationBranch) {
    const states = tree?.states.filter(s => s.branch_id === branch.id) ?? [];
    const source = tree?.states.find(s => s.id === branch.source_state_id);
    const current = branch.id === tree?.branch_id && !session.preview;
    return <section className="exploration-record" key={branch.id} aria-current={current ? "true" : undefined}
      aria-label={branch.kind === "research" ? branch.title : "项目探索"}>
      <div className="record-heading">
        {branch.kind === "research" ? <ScanSearch size={18} /> : <MessageSquare size={18} />}
        <div><h3>{branch.id === tree?.home_branch_id ? "项目探索" : branch.title}</h3>
          {current && <span className="record-current">正在查看</span>}
          {branch.scope?.length ? <p>{branch.scope.join(" · ")}</p> : null}
          {source && <small>起自：{source.label}</small>}
          {branch.origin === "recovered_research" && <small>历史重建 · 沿用原任务回答与材料，未重新运行</small>}
        </div>
        <button disabled={blocked} onClick={() => void perform(() => session.navigate("open", { branch_id: branch.id }))}>
          <ArrowUpRight size={16} />打开</button>
      </div>
      <details className="record-versions"><summary>历史记录 · {states.length}</summary>
        <ol>{[...states].reverse().map(state => <li key={state.id}>
          <button disabled={blocked} onClick={() => void perform(() => session.previewState(state.id))} aria-label={`预览 ${state.label}`}>
            <span>{state.label}</span><small>{state.projects} 个项目 · {timestamp(state.created_at)}</small>
          </button>
        </li>)}</ol>
      </details>
    </section>;
  }
  return <>
    <button className="exploration-records-button" title={title} aria-label={`探索记录：${title}`} aria-haspopup="dialog"
      aria-expanded={session.historyOpen} disabled={busy || session.managing}
      onClick={() => session.setHistoryOpen(true)}><History size={16} /><span>{title}</span><ChevronDown size={15} /></button>
    {createPortal(<dialog ref={modal} className="exploration-history-dialog" aria-label="探索记录"
      onCancel={() => session.setHistoryOpen(false)} onClose={() => session.setHistoryOpen(false)}>
      <header><div><History size={20} /><h2>探索记录</h2></div>
        <button title="关闭探索记录" aria-label="关闭探索记录" onClick={() => session.setHistoryOpen(false)}><X size={19} /></button></header>
      <div className="exploration-history-body">
        <nav aria-label="已保存的探索">
          {session.sessions.map(item => <button key={item.id} aria-current={item.id === session.id ? "page" : undefined}
            disabled={blocked} onClick={() => void perform(() => session.open(item.id), false)}><MessageSquare size={16} />
            <span>{item.title}<small>{timestamp(item.updated_at)}</small></span></button>)}
        </nav>
        <section className="branch-timeline" aria-label="探索与研究记录">
          {error && <p className="history-error" role="alert">{error}<button title="重试" onClick={() => setRetry(v => v + 1)}><RefreshCw size={16} /></button></p>}
          {loading && <p role="status">正在载入记录…</p>}
          {tree?.branches.filter(b => b.id === tree.home_branch_id).map(record)}
          <h3 className="research-list-title">项目研究</h3>
          {!tree?.branches.some(b => b.kind === "research") && <p className="history-notice">暂无项目研究</p>}
          {tree?.branches.filter(b => b.kind === "research").map(record)}
          {tree?.branches.some(b => b.origin === "legacy_archive" || (b.id !== tree.home_branch_id && b.kind !== "research")) &&
            <details className="legacy-records"><summary><Archive size={15} />旧记录归档</summary>
              {tree.branches.filter(b => b.origin === "legacy_archive" || (b.id !== tree.home_branch_id && b.kind !== "research")).map(b =>
                <section key={b.id}><h4>{b.title}</h4>{tree.states.filter(s => s.branch_id === b.id).map(state =>
                  <button key={state.id} disabled={blocked} onClick={() => void perform(() => session.previewState(state.id))}>
                    {state.label}<small>{state.projects} 个项目 · {timestamp(state.created_at)}</small></button>)}</section>)}
            </details>}
        </section>
      </div>
    </dialog>, document.body)}
  </>;
}
