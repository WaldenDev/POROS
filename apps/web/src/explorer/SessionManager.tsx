import { useEffect, useRef, useState } from "react";
import { Check, Pencil, Plus, RotateCcw, Trash2, X } from "lucide-react";
import ExplorationHistory from "./ExplorationHistory";
import type { ExplorerSessionController } from "./useExplorerSession";

export default function SessionManager({ session, busy }: { session: ExplorerSessionController; busy: boolean }) {
  const [mode, setMode] = useState<"rename" | "delete" | null>(null);
  const [title, setTitle] = useState("");
  const [error, setError] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const disabled = busy || session.managing || Boolean(session.preview);
  const currentTitle = session.sessions.find(item => item.id === session.id)?.title ?? session.initial?.title ?? "";
  useEffect(() => {
    if (mode) dialog.current?.showModal(); else dialog.current?.close();
  }, [mode]);
  async function perform(operation: () => Promise<void>) {
    setError("");
    try { await operation(); setMode(null); }
    catch (reason) { setError(reason instanceof Error ? reason.message : "会话操作失败，请重试。"); }
  }
  function open(value: typeof mode) {
    setTitle(currentTitle); setError(""); setMode(value);
  }
  return <>
    <nav className="agent-session-nav" aria-label="会话管理">
      <ExplorationHistory session={session} busy={busy} title={currentTitle || "新探索"} />
      <button type="button" title="新建会话" aria-label="新建会话" disabled={disabled} onClick={() => void session.create()}><Plus size={17} /></button>
      <button type="button" title="重命名会话" aria-label="重命名会话" disabled={disabled} onClick={() => open("rename")}><Pencil size={15} /></button>
      <button type="button" title="删除会话" aria-label="删除会话" disabled={disabled} onClick={() => open("delete")}><Trash2 size={15} /></button>
      <button type="button" title="重新载入会话" aria-label="重新载入会话" disabled={disabled} onClick={() => void session.reload()}><RotateCcw size={15} /></button>
    </nav>
    {error && !mode && <p className="agent-error" role="alert">{error}</p>}
    <dialog ref={dialog} className="session-dialog" aria-labelledby="session-dialog-title"
      onCancel={event => { if (session.managing) event.preventDefault(); else setMode(null); }}>
      <header><h2 id="session-dialog-title">{mode === "rename" ? "重命名会话" : "删除会话"}</h2>
        <button type="button" title="关闭" aria-label="关闭会话管理" disabled={session.managing} onClick={() => setMode(null)}><X size={18} /></button></header>
      {mode === "rename" && <form onSubmit={event => { event.preventDefault(); void perform(() => session.rename(title)); }}>
        <label htmlFor="session-title">会话名称</label>
        <input id="session-title" value={title} autoFocus maxLength={80} required disabled={session.managing}
          onChange={event => setTitle(event.target.value)} />
        <footer><button type="submit" disabled={!title.trim() || session.managing}><Check size={16} />保存名称</button></footer>
      </form>}
      {mode === "delete" && <><p>永久删除「{currentTitle}」？该会话的聊天、图谱与任务记录将被删除，无法撤销或恢复。</p>
        <footer><button type="button" disabled={session.managing} onClick={() => setMode(null)}>取消</button>
          <button type="button" disabled={session.managing} onClick={() => void perform(session.remove)}><Trash2 size={16} />确认删除</button></footer></>}
      {error && <p className="agent-error" role="alert">{error}</p>}
    </dialog>
  </>;
}
