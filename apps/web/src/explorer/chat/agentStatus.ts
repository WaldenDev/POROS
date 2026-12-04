import type { AgentRun } from "../history/sessionTypes";

export function agentError(run: AgentRun | null | undefined) {
  if (run?.error) return run.error;
  // Older deep-dive records kept provider failures only in the execution log.
  return run?.stop_reason === "deep_dive_error"
    ? "模型调用失败，深挖已中断；未分析不代表没有关系。已有材料保留，可点击继续重试。" : "";
}

// Execution metadata is authoritative; model prose is never parsed as status.
export function agentStatus(run: AgentRun | undefined, connection: "online" | "reconnecting" | "unknown", stopping: boolean, submitting: boolean) {
  if (connection === "unknown") return { label: "状态待确认", tone: "warning" };
  if (connection === "reconnecting") return { label: "连接中断 · 正在重连", tone: "warning" };
  if (stopping && run && ["queued", "running"].includes(run.status)) return { label: "正在停止", tone: "active" };
  if (submitting) return { label: "正在提交", tone: "active" };
  if (!run) return { label: "尚未开始", tone: "idle" };
  switch (run.status) {
    case "queued": return { label: "等待执行", tone: "active" };
    case "running": return { label: "正在执行", tone: "active" };
    case "completed": return { label: run.stop_reason === "partial_delivery" ? "部分材料已保留 · 回答未完成"
      : run.stop_reason === "awaiting_user" ? "等待你补充" : "本轮已结束", tone: run.stop_reason === "partial_delivery" ? "warning" : "done" };
    case "paused": return { label: run.stop_reason === "model_limit" ? "达到模型请求上限 · 已暂停"
      : run.stop_reason === "deep_dive_error" ? "深挖中断 · 已保留材料"
      : run.stop_reason === "step_limit" ? "达到步数上限 · 待继续"
      : run.stop_reason === "server_restart" ? "服务重启 · 已暂停" : "已暂停", tone: "warning" };
    case "failed": return { label: "执行失败", tone: "warning" };
    case "cancelled": return { label: "已停止", tone: "idle" };
    default: return { label: "状态待确认", tone: "warning" };
  }
}
