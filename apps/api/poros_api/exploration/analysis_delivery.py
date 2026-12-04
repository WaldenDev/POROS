"""Evidence-only delivery when analysis or the final model response cannot complete."""


def analysis_fallback(request, atlas, reason):
    targets = request.get("repositories", [])
    items = {r["name"].casefold(): r for r in (atlas or {}).get("understandings", []) if r.get("facts")}
    lines = ["本轮针对 " + "、".join(targets) + " 的文档分析未能完整交付。"]
    delivered = 0
    for name in targets:
        item = items.get(name.casefold())
        lines.append("\n" + name)
        if not item:
            lines.append("尚无通过校验的事实，暂时无法判断其机制亮点；不代表项目没有这些能力。")
            continue
        delivered += 1
        for fact in item["facts"]:
            url = (fact.get("citation") or {}).get("url")
            lines.append("- " + fact["claim"] + (f" [文档依据]({url})" if url else ""))
        lines.extend("- 待确认：" + question for question in item.get("unknowns", []))
    errors = (atlas or {}).get("metrics", {}).get("validation_errors", [])
    if errors:
        lines.append("\n原因：材料提取结果存在结构校验错误，未通过的内容没有作为事实使用。")
    elif reason == "analysis_failed":
        lines.append("\n原因：本轮材料整理未成功完成。")
    elif not delivered:
        lines.append("\n原因：当前材料未产出通过校验的事实，无法据此完成机制分析。")
    else:
        lines.append("\n最终综合回答未完成，以上仅列出已保留的文档事实，不代替完整对比结论。")
    warnings = (atlas or {}).get("warnings", [])
    if warnings:
        lines.append("材料限制：" + "；".join(warnings[:4]))
    lines.append("你指定的项目已保留，无需重新选择；之后可以针对同一问题重试。当前读取范围为仓库描述和 README，不是源码审计。")
    return {"answer": "\n".join(lines), "status": "completed" if delivered else "failed",
            "stop_reason": "partial_delivery" if delivered else "analysis_failed", "delivery_reason": reason}
