import { ArrowLeft, Eye, ScanSearch } from "lucide-react";
import { useState } from "react";
import ChatMarkdown from "../chat/ChatMarkdown";
import SessionManager from "./SessionManager";
import type { ExplorerSessionController } from "./useExplorerSession";

export default function HistoryPreview({ session, names }: { session: ExplorerSessionController; names: string[] }) {
  const [error, setError] = useState("");
  async function research() {
    try { await session.startResearch(names); }
    catch (e) { setError(e instanceof Error ? e.message : "创建研究失败"); }
  }
  return <section className="agent-chat history-preview" aria-label="历史预览">
    <header><Eye size={18} /><strong>历史预览</strong><span>只读</span></header>
    <SessionManager session={session} busy={false} />
    <div className="workspace-context"><span>{session.preview?.label}</span>
      <button disabled={session.managing} onClick={() => void session.exitPreview()}><ArrowLeft size={16} />返回当前进度</button></div>
    <div className="agent-messages" role="log">
      {!session.preview?.messages.length && <p className="agent-welcome">此记录未保存对应对话。</p>}
      {session.preview?.messages.map((m, i) => <article key={m.id ?? i} data-role={m.role}>
        <div className="agent-message-heading"><small>{m.role === "user" ? "你" : "POROS"}</small></div>
        <ChatMarkdown content={m.content} />
      </article>)}
    </div>
    <footer className="preview-actions">
      <span>已选 {names.length} 个项目</span>
      <button disabled={names.length < 2 || session.managing} onClick={() => void research()}><ScanSearch size={16} />从这里开始研究</button>
    </footer>
    {error && <p className="agent-error" role="alert">{error}</p>}
  </section>;
}
