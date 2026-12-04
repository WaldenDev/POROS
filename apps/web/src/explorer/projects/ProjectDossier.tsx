import { useEffect, useRef, useState } from "react";
import { ArrowLeft, ArrowRight, BookOpen, ExternalLink, RefreshCw, X } from "lucide-react";
import { fetchExplore, repoPath } from "../api";
import type { DocumentPage, DossierView, Fact, Repo } from "../contracts";
import { roles } from "../contracts";
import "./dossier.css";

const groups: [Fact["kind"], string][] = [["purpose", "解决什么问题"], ["mechanism", "如何实现"],
  ["interface", "接口与集成"], ["boundary", "边界与条件"]];

function LocalSource({ dossier, document, start, close }: {
  dossier: string; document: string; start: number; close: () => void;
}) {
  const [line, setLine] = useState(start), [page, setPage] = useState<DocumentPage>();
  const [error, setError] = useState(""), [loading, setLoading] = useState(true), [retry, setRetry] = useState(0);
  const section = useRef<HTMLElement>(null);
  useEffect(() => { section.current?.scrollIntoView({ block: "nearest" }); }, [page, error]);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true); setError(""); setPage(undefined);
    fetchExplore<DocumentPage>(`/dossiers/${dossier}/documents/${document}?start_line=${line}`, undefined, controller.signal)
      .then(value => { if (!controller.signal.aborted) setPage(value); })
      .catch(e => { if (!controller.signal.aborted) setError(e.message); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [dossier, document, line, retry]);
  return <section ref={section} className="dossier-source" aria-label="本地原文">
    <header><strong>{page?.path ?? "README 原文"}</strong>
      <button onClick={close} title="关闭原文" aria-label="关闭原文"><X size={16} /></button></header>
    {loading && <p role="status">读取本地原文…</p>}
    {error && <p role="alert">{error} <button onClick={() => setRetry(v => v + 1)} title="重试原文" aria-label="重试原文"><RefreshCw size={15} /></button></p>}
    {page && <><div className="source-lines">{page.lines.map(row => <div key={row.number}>
      <span>{row.number}</span><code>{row.text || " "}</code></div>)}</div>
      <footer><span>L{page.range[0]}–{page.range[1]} / {page.total_range[1]} 行</span>
        <button disabled={line <= page.total_range[0]} onClick={() => setLine(Math.max(page.total_range[0], line - 80))}
          title="上一段原文" aria-label="上一段原文"><ArrowLeft size={16} /></button>
        <button disabled={page.range[1] >= page.total_range[1]} onClick={() => setLine(page.range[1] + 1)}
          title="下一段原文" aria-label="下一段原文"><ArrowRight size={16} /></button></footer></>}
  </section>;
}

export default function ProjectDossier({ repo }: { repo: Repo }) {
  const [view, setView] = useState<DossierView>(), [error, setError] = useState("");
  const [loading, setLoading] = useState(false), [retry, setRetry] = useState(0);
  const [source, setSource] = useState<{ id: string; start: number }>();
  useEffect(() => {
    const controller = new AbortController();
    setView(undefined); setError(""); setSource(undefined);
    if (!repo.baseline_dossier_id) { setLoading(false); return; }
    setLoading(true);
    fetchExplore<DossierView>(repoPath(repo) + "/dossier?version=" + encodeURIComponent(repo.baseline_dossier_id), undefined, controller.signal)
      .then(value => { if (!controller.signal.aborted) setView(value); })
      .catch(e => { if (!controller.signal.aborted) setError(e.message); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [repo.id, repo.name, repo.baseline_dossier_id, retry]);
  if (!repo.baseline_dossier_id) return <p className="dossier-status" role="status">
    {repo.baseline_backfill ? `历史节点 · ${repo.baseline_backfill.message}` : "历史节点 · 尚未建立 README 基础档案"}</p>;
  if (loading) return <p role="status">加载项目档案…</p>;
  if (error) return <p role="alert">{error} <button onClick={() => setRetry(v => v + 1)} title="重试档案" aria-label="重试档案"><RefreshCw size={16} /></button></p>;
  const dossier = view?.dossier;
  if (!dossier) return null;
  const item = dossier.understanding;
  function factRow(fact: Fact) {
    return <div className="dossier-fact" key={fact.id}><p>{fact.claim}</p>
      <details className="atlas-evidence"><summary>原文依据 · L{fact.citation.start_line}</summary>
        <blockquote>{fact.citation.excerpt}</blockquote>
        <div className="dossier-source-actions">
          {fact.citation.document_version_id && <button onClick={() => setSource({ id: fact.citation.document_version_id!, start: fact.citation.start_line })}>
            <BookOpen size={14} />查看本地上下文</button>}
          <a href={fact.citation.url} target="_blank" rel="noreferrer">GitHub 原文 <ExternalLink size={13} /></a>
        </div>
      </details></div>;
  }
  return <section className="project-dossier" aria-label="README 基础档案">
    <div className="dossier-status"><BookOpen size={16} /><strong>{dossier.reading?.complete ? "README 基础分析完成" : "历史片段分析"}</strong>
      <span>{roles[item.role]}</span></div>
    <p className="dossier-meta">材料日期 {new Date(item.fetched_at).toLocaleDateString()} · {dossier.reading?.characters.toLocaleString() ?? "未知"} 字符 · {item.facts.length} 条事实</p>
    {groups.map(([kind, title]) => {
      const facts = item.facts.filter(f => f.kind === kind);
      return <section className="dossier-group" key={kind}><h3>{title}</h3>
        {facts.length ? <>{facts.slice(0, 2).map(factRow)}{facts.length > 2 && <details>
          <summary>更多 · {facts.length - 2}</summary>{facts.slice(2).map(factRow)}</details>}</>
          : <p className="muted">已读材料中未提取到可引用的说明。</p>}</section>;
    })}
    <section className="dossier-group"><h3>尚待确认</h3>{item.unknowns.length
      ? <><p className="muted">分段阅读记录，尚未跨章节复核。</p><ul>{item.unknowns.map(text => <li key={text}>{text}</li>)}</ul></>
      : <p className="muted">暂无已记录问题，不代表所有能力均已验证。</p>}</section>
    <details className="dossier-provenance"><summary>来源与版本</summary>
      <p>{dossier.model} · {dossier.prompt_version}</p>
      {view.documents.map(doc => <div key={doc.id}><button onClick={() => setSource({ id: doc.id, start: doc.range[0] })}>
        <BookOpen size={14} />{doc.path} · {doc.range[1]} 行</button>
        <p>提交 {doc.commit_sha.slice(0, 12) || "未记录"} · 本地已保存</p></div>)}
      <p>基于仓库文档，不含源码审计或功能实测。</p>
    </details>
    {source && <LocalSource key={`${source.id}:${source.start}`} dossier={dossier.id} document={source.id} start={source.start} close={() => setSource(undefined)} />}
  </section>;
}
