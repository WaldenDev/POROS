import type { AgentRun } from "../history/sessionTypes";

export default function AgentMetrics({ run }: { run?: AgentRun }) {
  if (!run) return null;
  const metrics = run.metrics;
  if (!metrics) return <p className="agent-metrics-unavailable">本轮调用统计不可用</p>;
  return <details className="agent-metrics">
    <summary>模型尝试 {metrics.model.attempts} 次 · 其中重试 {metrics.model.retries} 次</summary>
    <dl>
      <div><dt>模型请求（不含重试）</dt><dd>{metrics.model.requests}</dd></div>
      <div><dt>决策 / 检索增强尝试</dt><dd>{metrics.by_source.agent.attempts}</dd></div>
      <div><dt>材料 / 关系整理尝试</dt><dd>{metrics.by_source.analysis.attempts}</dd></div>
      <div><dt>候选池（含历史）</dt><dd>{metrics.projects.candidates}</dd></div>
      <div><dt>当前展示</dt><dd>{metrics.projects.displayed}</dd></div>
      <div><dt>已有材料（含复用）</dt><dd>{metrics.projects.with_materials}</dd></div>
    </dl>
    <p>调用数仅计本轮，不等于执行步数或计费次数。已有材料不代表完整读完或核实。</p>
    {metrics.partial && <p>深读任务尚未结束，当前仅统计已观察到的调用。</p>}
  </details>;
}
