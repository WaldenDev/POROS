import { X } from "lucide-react";

export default function ChatSelection({ names, locked, fixed = false, onRemove }: {
  names: string[]; locked: boolean; fixed?: boolean; onRemove: (name: string) => void;
}) {
  if (!names.length) return null;
  const shortName = (name: string) => name.split("/").pop() || name;
  return <section className="chat-selection" aria-label="对话选集" aria-busy={locked}>
    <div className="chat-selection-heading"><span>{fixed ? "研究项目" : "讨论项目"} · {names.length}</span>{locked && <span>{fixed ? "范围固定" : "本轮已锁定"}</span>}</div>
    <ul>{names.map(name => <li key={name} title={name}>
      <span>{names.filter(other => shortName(other) === shortName(name)).length > 1 ? name : shortName(name)}</span>
      {!fixed && <button type="button" aria-label={`移出讨论 ${name}`} title={locked ? "任务结束或停止后可修改" : `移出讨论 ${name}`}
        disabled={locked} onClick={() => onRemove(name)}><X size={13} /></button>}
    </li>)}</ul>
  </section>;
}
