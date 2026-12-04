import { useEffect, useRef, type ReactNode } from "react";
import { List, ListChecks, Orbit, Settings2, X } from "lucide-react";
import SearchFilterBar from "../SearchFilterBar";
import type { SearchFilters } from "../searchFilters";
import "./toolbar.css";

type Props = {
  view: "graph" | "list";
  onView: (view: "graph" | "list") => void;
  count: number;
  busy: boolean;
  readOnly: boolean;
  filterLocked?: boolean;
  notice: string;
  filters: SearchFilters;
  appliedFilters: SearchFilters;
  onFilters: (filters: SearchFilters) => void;
  topics: string[];
  topic: string;
  onTopic: (topic: string) => void;
  route: string;
  onClearRoute: () => void;
  showTopics: boolean;
  showLinks: boolean;
  onTopics: (value: boolean) => void;
  onLinks: (value: boolean) => void;
  selecting: boolean;
  selectionLocked?: boolean;
  onSelecting: () => void;
  history?: ReactNode;
};

export default function GraphToolbar(props: Props) {
  const root = useRef<HTMLElement>(null);
  useEffect(() => {
    function close(event: PointerEvent | KeyboardEvent) {
      if (event instanceof KeyboardEvent ? event.key !== "Escape" : root.current?.contains(event.target as Node)) return;
      root.current?.querySelectorAll<HTMLDetailsElement>("details[open]").forEach(details => {
        details.open = false;
        if (event instanceof KeyboardEvent) details.querySelector("summary")?.focus();
      });
    }
    document.addEventListener("pointerdown", close);
    document.addEventListener("keydown", close);
    return () => { document.removeEventListener("pointerdown", close); document.removeEventListener("keydown", close); };
  }, []);
  const filters = [props.appliedFilters.min_stars ? `Star ≥ ${props.appliedFilters.min_stars.toLocaleString()}` : "",
    props.appliedFilters.language, props.appliedFilters.pushed_days ? `近 ${props.appliedFilters.pushed_days} 天提交` : ""].filter(Boolean);
  return <section className="graph-toolbar" aria-label="图谱工具栏" ref={root}>
    <div className="graph-tool-row">
      <div className="view-switch" role="group" aria-label="展示方式">
        <button title="图谱" aria-label="图谱" aria-pressed={props.view === "graph"} onClick={() => props.onView("graph")}><Orbit size={16} /><span>图谱</span></button>
        <button title="列表" aria-label="列表" aria-pressed={props.view === "list"} onClick={() => props.onView("list")}><List size={16} /><span>列表</span></button>
      </div>
      <span className="graph-project-count">{props.count} 个项目{props.readOnly && " · 快照"}</span>
      <div className="graph-tool-actions">
        <SearchFilterBar value={props.filters} onChange={props.onFilters} busy={props.busy} disabled={props.readOnly || props.filterLocked}
          topics={props.topics} topic={props.topic} onTopic={props.onTopic} />
        <details className="graph-display" name="graph-options">
          <summary title="显示设置" aria-label="显示设置"><Settings2 size={16} /><span>显示</span></summary>
          <div className="graph-options-panel">
            <label><input type="checkbox" checked={props.showTopics} onChange={event => props.onTopics(event.target.checked)} />Topic 节点</label>
            <label><input type="checkbox" checked={props.showLinks} onChange={event => props.onLinks(event.target.checked)} />连线</label>
          </div>
        </details>
        <button className="selection-toggle" title={props.selecting ? "结束多选" : "选择多个项目"}
          aria-label="多选" disabled={props.selectionLocked} aria-pressed={props.selecting} onClick={props.onSelecting}><ListChecks size={17} /><span>多选</span></button>
      </div>
      {props.history}
    </div>
    {(props.topic || props.route || filters.length > 0) && <div className="graph-active-filters" aria-label="当前筛选条件">
      {props.topic && <button title="清除主题筛选" aria-label={`清除主题筛选 ${props.topic}`} onClick={() => props.onTopic("")}>{props.topic}<X size={13} /></button>}
      {props.route && <button title="清除路线筛选" aria-label="清除路线筛选" onClick={props.onClearRoute}>{props.route}<X size={13} /></button>}
      {!!filters.length && <span>{filters.join(" · ")}</span>}
    </div>}
    {(props.busy || props.notice) && <p className="graph-tool-status" role="status">{props.busy ? "正在检索与整理 README…" : props.notice}</p>}
  </section>;
}
