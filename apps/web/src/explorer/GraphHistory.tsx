import { useEffect, useRef, useState } from "react";
import { ArrowLeft, ArrowRight, RefreshCw } from "lucide-react";
import { fetchExplore } from "./api";
import type { ExplorerSessionController } from "./useExplorerSession";
import ExplorationHistory from "./ExplorationHistory";

type Version = { id: number; projects: number };
type Navigation = { versions: Version[]; current_version_id: number | null; total?: number; current_position?: number };

export default function GraphHistory({ session, busy, revision }: {
  session: ExplorerSessionController; busy: boolean; revision: number;
}) {
  return session.initial?.exploration ? <ExplorationHistory session={session} busy={busy} title={session.initial.title || "新探索"} />
    : <LegacyGraphHistory session={session} busy={busy} revision={revision} />;
}

function LegacyGraphHistory({ session, busy, revision }: {
  session: ExplorerSessionController; busy: boolean; revision: number;
}) {
  const [navigation, setNavigation] = useState<Navigation>({ versions: [], current_version_id: null });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const acting = useRef(false);
  useEffect(() => {
    if (busy) return;
    let cancelled = false;
    setLoading(true);
    void (async () => {
      await session.flush();
      const result = await fetchExplore<Navigation>(`/sessions/${session.id}/graph-history?window=true`);
      if (!cancelled) { setNavigation(result); setError(""); }
    })().catch(reason => {
      if (!cancelled) setError(reason instanceof Error ? reason.message : "读取图谱历史失败");
    }).finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [session.id, busy, revision, retry]);
  const versions = navigation.versions ?? [];
  const index = versions.findIndex(v => v.id === navigation.current_version_id);
  const blocked = busy || loading || session.managing || Boolean(error);
  async function move(offset: number) {
    const target = versions[index + offset];
    if (acting.current || blocked || !target || index < 0) return;
    acting.current = true; setLoading(true); setError("");
    try { await session.restoreGraph(target.id); }
    catch (reason) { setError(reason instanceof Error ? reason.message : "切换图谱失败"); }
    finally { acting.current = false; setLoading(false); }
  }
  return <div className="graph-history" role="group" aria-label="图谱历史">
    <button title="上一版图谱" aria-label="上一版图谱" disabled={blocked || index <= 0}
      onClick={() => void move(-1)}><ArrowLeft size={17} /></button>
    <span aria-live="polite" aria-label="当前图谱版本">{index < 0 ? "—" : `${navigation.current_position ?? index + 1} / ${navigation.total ?? versions.length}`}</span>
    <button title="下一版图谱" aria-label="下一版图谱" disabled={blocked || index < 0 || index >= versions.length - 1}
      onClick={() => void move(1)}><ArrowRight size={17} /></button>
    {error && <><button title="重试读取历史" aria-label="重试读取历史" onClick={() => setRetry(v => v + 1)}><RefreshCw size={16} /></button>
      <span className="graph-history-error" role="alert">{error}</span></>}
  </div>;
}
