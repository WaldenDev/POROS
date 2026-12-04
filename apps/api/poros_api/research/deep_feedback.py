"""Deterministic recovery feedback and advisory loop detection, separate from agent policy."""

from poros_api.knowledge.atlas_sources import digest


def progress_marker(state):
    return digest([sorted(d["window_id"] for d in state["documents"]),
                   sorted(f["id"] for item in state["items"].values() for f in item["facts"]),
                   state["pairs"], state.get("relations", [])])


def action_arguments(action):
    fields = {
        "repo_map": ("repo_id", "query", "offset"),
        "search_code": ("repo_id", "query", "directory", "offset"),
        "read_symbol": ("repo_id", "symbol_id"), "follow_symbol": ("repo_id", "symbol_id"),
        "list_files": ("repo_id", "directory"), "read_files": ("repo_id", "files"),
        "recall_context": ("repo_id", "section", "query", "offset", "references"),
        "record_facts": ("facts",), "finish": ("relations", "pairs", "summary"),
        "delegate": ("tasks",),
    }
    return action.model_dump(include=set(fields[action.tool]))


def record_observation(state, action, observed):
    history = state["history"]
    signature = digest([action.tool, action_arguments(action)])
    marker = progress_marker(state)
    # Compare an identical result as well as arguments. Changed search results are real feedback.
    result_key = digest({k: v for k, v in observed.items() if k not in {"snapshot_reused", "navigation_reused"}})
    previous = [entry for entry in history[-8:] if entry.get("call_signature") == signature
                and entry.get("progress_marker") == marker and entry.get("result_signature") == result_key]
    entry = {**observed, "call_signature": signature, "result_signature": result_key, "progress_marker": marker}
    count = len(previous) + 1
    if count >= 3 and action.tool != "recall_context":
        entry["recovery"] = {"code": "repeated_without_progress", "count": count,
            "hint": "相同调用和结果未增加材料或事实。先利用已有结果，改变检索位置 / 关键词，或交付已有结论。"
                    "需要找回旧材料时使用 recall_context；不是要求凑满调用次数。"}
    if action.tool in {"repo_map", "search_code"} and not observed.get("error"):
        recent = [h for h in history[-8:] if h.get("repo_id") == action.repo_id
                  and h.get("tool") in {"repo_map", "search_code"} and h.get("progress_marker") == marker]
        navigation = next((n for n in state.get("code_navigation", [])
                           if n.get("reference") == observed.get("reference")), {})
        result = navigation.get("result", {})
        candidates = result.get("matches") or result.get("files") or []
        targets = []
        for candidate in candidates:
            if not isinstance(candidate, dict) or not candidate.get("path"):
                continue
            target = {"path": candidate["path"]}
            if candidate.get("line") is not None:
                target["line"] = candidate["line"]
            if candidate.get("symbol"):
                target["symbol_id"] = candidate["symbol"]["id"]
            if target not in targets:
                targets.append(target)
            if len(targets) == 3:
                break
        if recent and targets:
            entry["recovery"] = {"code": "inspect_located_targets", "repo_id": action.repo_id,
                "reference": observed.get("reference"), "targets": targets,
                "hint": "已有具体定位结果。若与当前问题相关，优先 read_symbol 或 read_files 查看实现，"
                        "不要再次搜索同一位置；若仍不相关，可缩小范围或更换关键词。定位线索不等于源码证据。"}
    history.append(entry)
    return entry


def validation_feedback(exc):
    result = []
    for error in exc.errors(include_input=False, include_context=True, include_url=False)[:8]:
        limits = {key: value for key, value in error.get("ctx", {}).items()
                  if key in {"min_length", "max_length", "ge", "gt", "le", "lt"} and type(value) in {int, float}}
        result.append({"location": list(error["loc"]), "type": error["type"], **({"limits": limits} if limits else {})})
    return result
