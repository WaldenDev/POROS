import type { Atlas, DeepDive, Repo } from "../contracts";
import { Link2 } from "lucide-react";

const labels = { unexamined: "未分析", failed: "失败", insufficient: "证据不足", supported: "已有关系" };

export default function DeepDiveCoverage({ result, atlas, repos, onRelations }: {
  result?: DeepDive;
  atlas?: Atlas;
  repos: Repo[];
  onRelations?: (ids: string[]) => void;
}) {
  if (!result) return null;
  const selective = result.completion_basis === "selected_findings";
  const unexamined = result.pairs.filter(pair => pair.status === "unexamined");
  const visiblePairs = selective ? result.pairs.filter(pair => pair.status !== "unexamined") : result.pairs;
  const repoName = (id: string) => atlas?.understandings.find(item => item.repo_id === id)?.name
    ?? repos.find(repo => repo.id === id)?.name ?? id;
  return <details className="agent-events deep-dive-coverage" aria-label="深挖覆盖情况">
    <summary>{selective ? "设计探索 · 本轮已交付" : `深挖覆盖 · ${result.status === "complete" ? "已完成" : "部分结果"}`}{result.cached ? " · 缓存" : ""}</summary>
    {selective && result.summary && <p>{result.summary}</p>}
    <p>{Object.entries(labels).map(([status, label]) =>
      `${label} ${result.pairs.filter(pair => pair.status === status).length}`).join(" · ")}</p>
    <p>{result.reused_facts != null ? `复用事实 ${result.reused_facts} · 补读文件` : "已读文件"} {result.files_read} · 模型请求 {result.model_attempts}/{result.model_attempt_limit ?? 20}</p>
    <ul>{visiblePairs.map((pair, index) => {
      const ids = atlas?.relations.filter(relation =>
        (relation.source === pair.source && relation.target === pair.target) ||
        (relation.source === pair.target && relation.target === pair.source)).map(relation => relation.id) ?? [];
      return <li key={`${pair.source}:${pair.target}:${index}`}>
        <strong>{repoName(pair.source)} / {repoName(pair.target)}</strong> · {labels[pair.status]}<p>{pair.reason}</p>
        {pair.status === "supported" && ids.length > 0 && onRelations && <button type="button"
          onClick={() => onRelations(ids)}><Link2 size={14} />查看关系</button>}
      </li>;
    })}</ul>
    {selective && unexamined.length > 0 && <details><summary>未展开 {unexamined.length} 组项目</summary>
      <ul>{unexamined.map(pair => <li key={`${pair.source}:${pair.target}`}>{repoName(pair.source)} / {repoName(pair.target)}</li>)}</ul>
    </details>}
    {!!result.open_questions?.length && <div><strong>可继续探讨</strong>
      <ul>{result.open_questions.map(question => <li key={question}>{question}</li>)}</ul></div>}
    <p>未连线不代表没有关系；以上状态仅反映本轮材料覆盖。</p>
  </details>;
}
