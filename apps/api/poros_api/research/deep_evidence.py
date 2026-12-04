"""Ground deep-dive output and merge it without replacing unrelated graph knowledge."""

from copy import deepcopy
from itertools import combinations
import re

from pydantic import Field, ValidationError

from poros_api.knowledge.atlas_contracts import FactDraft, Quote, UnderstandingDraft
from poros_api.knowledge.atlas_sources import digest, now
from poros_api.knowledge.atlas_validation import explicit_reference, ground_understanding
from poros_api.research.deep_contracts import DeepFact, DeepRelation, LineFact, PairVerdict, VERSION
from poros_api.research.deep_context import prepare_context
from poros_api.research.deep_memory import restore_evidence
from poros_api.research.deep_feedback import validation_feedback
from poros_api.research.deep_tasks import task_reports


class SourceQuote(Quote):
    excerpt: str = Field(min_length=1, max_length=4000)


class SourceFact(FactDraft):
    citation: SourceQuote


class SourceUnderstanding(UnderstandingDraft):
    facts: list[SourceFact] = Field(min_length=1, max_length=6)


def pair_key(source, target):
    return tuple(sorted((source, target)))


def dependency_declaration(excerpt, target):
    """Conservative declaration gate; a linked project alone is not a dependency."""
    if not explicit_reference([{"citation": {"excerpt": excerpt}}], target):
        return False
    speculative = r"\b(could|would|might|may|if|future|planned?|planning|propos\w*|not|never|without)\b|尚未|计划|未来|可能|如果|并未|不依赖"
    affirmative = r"\b(depends? on|requires?|uses?|integrates? with|built on|powered by|backed by)\b|依赖于?|基于|使用|已集成"
    return not re.search(speculative, excerpt, re.I) and bool(re.search(affirmative, excerpt, re.I))


def initial_state(repos, question, library, base_atlas):
    items = {}
    previous = {item["repo_id"]: item for item in (base_atlas or {}).get("understandings", [])}
    for repo in repos:
        dossier = library.dossier(repo.get("baseline_dossier_id", ""))
        item = (dossier or {}).get("understanding")
        if item and item["repo_id"] == repo["id"] and item["name"].casefold() == repo["name"].casefold():
            items[repo["id"]] = deepcopy(item)
        else:
            items[repo["id"]] = {"repo_id": repo["id"], "name": repo["name"], "role": "application",
                                 "facts": [], "unknowns": [], "snapshot_hash": "", "fetched_at": now()}
        old = previous.get(repo["id"], {})
        if old.get("name", "").casefold() == repo["name"].casefold():
            _reuse_graph_facts(items[repo["id"]], old, dossier, library)
    state = {"version": VERSION, "repositories": deepcopy(repos), "question": question, "items": items,
            "reused_facts": sum(len(item["facts"]) for item in items.values()),
            "base_atlas": deepcopy(base_atlas), "revisions": {}, "documents": [], "directories": {},
            "relations": [], "warnings": [], "history": [],
            "pairs": [{"source": a["id"], "target": b["id"], "status": "unexamined", "reason": "尚未分析"}
                      for a, b in combinations(repos, 2)]}
    restore_evidence(state, library)
    state["reused_facts"] = sum(len(item["facts"]) for item in items.values())
    return state


def _reuse_graph_facts(item, old, baseline, library):
    """Only reuse current-graph facts verifiable against the baseline's pinned version."""
    if not baseline:
        return
    documents = {doc["id"]: doc for doc in library.documents(item["repo_id"])}
    commits = {documents[source["document_version_id"]]["commit_sha"]
               for source in baseline.get("reading_sources", []) if source["document_version_id"] in documents}
    commits.discard("")
    if len(commits) != 1:
        return
    seen = {fact["id"] for fact in item["facts"]}
    for fact in old.get("facts", []):
        citation = fact.get("citation", {})
        doc = documents.get(citation.get("document_version_id"))
        if fact.get("id") in seen or fact.get("repo_id") != item["repo_id"] or not doc:
            continue
        if (doc["commit_sha"] not in commits or citation.get("commit") != doc["commit_sha"]
                or doc["name"].casefold() != item["name"].casefold()
                or citation.get("url", "").split("#L", 1)[0] != doc["url"]):
            continue
        try:
            saved = library.read_document(doc["id"], citation["start_line"], citation["end_line"])
            if citation["excerpt"] and citation["excerpt"] in saved["text"]:
                item["facts"].append(deepcopy(fact))
                seen.add(fact["id"])
        except (OSError, KeyError, ValueError):
            continue


def record_facts(state, rows, store):
    prepare_context(state)
    accepted, added, errors, fact_ids = 0, 0, [], []
    for index, row in enumerate(rows):
        line_based = isinstance(row, dict) and isinstance(row.get("citation"), dict) and "window_id" in row["citation"]
        try:
            draft = (LineFact if line_based else DeepFact).model_validate(row)
        except ValidationError as exc:
            # Return field/type diagnostics, never echo rejected model content.
            errors.append({"record": index, "code": "fact_schema",
                           "reason": "事实字段格式不符；按 facts schema 修正对应字段，优先使用行范围引用。",
                           "fields": [{"location": list(e["loc"]), "type": e["type"]}
                                      for e in exc.errors(include_input=False, include_context=False,
                                                          include_url=False)[:8]]})
            continue
        item = state["items"].get(draft.repo_id)
        if item is None:
            errors.append({"record": index, "code": "unknown_repository",
                           "reason": "repo_id 不在本轮选集中。", "allowed_repo_ids": list(state["items"])})
            continue
        documents = [d for d in state["documents"] if d["repo_id"] == draft.repo_id]
        if line_based:
            quote = draft.citation
            doc = next((d for d in documents if d["window_id"] == quote.window_id), None)
            if doc is None:
                errors.append({"record": index, "code": "unread_window", "reason": "只能引用当前项目已经读过的窗口。",
                               "read_window_ids": [d["window_id"] for d in documents]})
                continue
            end = doc["start_line"] + len(doc["text"].splitlines()) - 1
            if not doc["start_line"] <= quote.start_line <= quote.end_line <= end or quote.end_line - quote.start_line >= 40:
                errors.append({"record": index, "code": "citation_range", "reason": "引用须位于已读窗口内，最多40行。",
                               "start_line": doc["start_line"], "end_line": end})
                continue
            lines = doc["text"].splitlines(keepends=True)
            excerpt = "".join(lines[quote.start_line - doc["start_line"]:quote.end_line - doc["start_line"] + 1])
            if not excerpt.strip() or len(excerpt) > 4000:
                errors.append({"record": index, "code": "citation_size", "reason": "请选择更短的有效行范围；最多4000字符，不会静默截断。"})
                continue
            # Ground against the selected span, not the first identical string elsewhere in the file.
            doc = {**doc, "text": excerpt, "start_line": quote.start_line, "end_line": quote.end_line}
            fact = {"kind": draft.kind, "claim": draft.claim,
                    "citation": {"document_id": doc["id"], "excerpt": excerpt}}
        else:
            doc, fact = _legacy_citation(draft, documents, index, errors)
            if doc is None:
                continue
        try:
            parsed = SourceUnderstanding.model_validate({
                "repo_id": draft.repo_id, "role": item["role"], "facts": [fact], "unknowns": []})
            grounded, rejected = ground_understanding(parsed, {
                "repo_id": draft.repo_id, "name": item["name"], "hash": doc["snapshot_hash"],
                "fetched_at": doc.get("fetched_at", now()), "documents": [doc]})
            if rejected:
                raise ValueError("Unmatched citation")
            store.library.save_dossier(grounded, kind="focused", focus=state["question"],
                                       model=state["model"], prompt_version=VERSION)
            seen = {f["id"] for f in item["facts"]}
            fresh = [f for f in grounded["facts"] if f["id"] not in seen]
            item["facts"].extend(fresh)
            added += len(fresh)
            fact_ids.extend(f["id"] for f in grounded["facts"])
            accepted += 1
        except (ValidationError, KeyError, ValueError):
            errors.append({"record": index, "code": "archive_validation",
                           "reason": "原文已匹配，但归档或行号核验未通过；该事实未保存，不应反复改写同一引文。"})
    return {"accepted": accepted, "added": added, "fact_ids": list(dict.fromkeys(fact_ids)), "rejected": errors}


def _legacy_citation(draft, documents, index, errors):
    """Accept old action records without changing their stricter quote contract."""
    doc = next((d for d in documents if d["id"] == draft.citation.document_id), None)
    if doc is None:
        errors.append({"record": index, "code": "unread_document",
                       "reason": "document_id 不是该项目已读窗口的 id；不能使用路径、文档版本 ID 或其他项目的材料。",
                       "read_document_ids": list(dict.fromkeys(d["id"] for d in documents))})
        return None, None
    doc = next((d for d in documents if d["id"] == draft.citation.document_id
                and draft.citation.excerpt in d["text"]), None)
    if doc is None:
        errors.append({"record": index, "code": "excerpt_mismatch",
                       "reason": "excerpt 不在已读原文中；建议改用 window_id + start_line/end_line 自动引用。"})
        return None, None
    return doc, draft.model_dump(exclude={"repo_id"})


def validated_relation(draft, state):
    items = state["items"]
    pair = {draft.source, draft.target}
    facts = {f["id"]: f for item in items.values() for f in item["facts"]}
    evidence = [facts[key] for key in dict.fromkeys(draft.fact_ids) if key in facts]
    if len(pair) != 2 or not pair <= items.keys() or len(evidence) != len(set(draft.fact_ids)):
        raise ValueError("Unknown endpoints or facts")
    owners = {f["repo_id"] for f in evidence}
    if not owners <= pair:
        raise ValueError("Evidence belongs to another project")
    if draft.kind == "integrates":
        source = [f for f in evidence if f["repo_id"] == draft.source]
        quote = draft.integration_quote
        if not quote or not source or not any(
            f["citation"]["document_id"] == quote.document_id and quote.excerpt in f["citation"]["excerpt"]
            for f in source
        ) or not dependency_declaration(quote.excerpt, items[draft.target]["name"]):
            raise ValueError("Dependency needs an explicit source declaration")
        if items[draft.source]["role"] == "resource":
            raise ValueError("Resource lists cannot establish integration")
    elif owners != pair:
        raise ValueError("Comparison and composition require both endpoints")
    endpoints = [draft.source, draft.target] if draft.kind == "integrates" else sorted(pair)
    return {"id": "relation:" + digest([*endpoints, draft.kind])[:20],
            **draft.model_dump(exclude={"integration_quote"}), "fact_ids": list(dict.fromkeys(draft.fact_ids)),
            "basis": "documented" if draft.kind == "integrates" else "inference",
            "pending_checks": ["仅静态阅读材料，未安装或执行项目"] +
                              (["接口兼容性与实际组合效果尚未验证"] if draft.kind == "complements" else [])}


def finish_pairs(state, relation_rows, pair_rows):
    known = {pair_key(p["source"], p["target"]): p for p in state["pairs"]}
    relations, failed, errors = [], set(), []
    for index, row in enumerate(relation_rows):
        try:
            draft = DeepRelation.model_validate(row)
            relation = validated_relation(draft, state)
            relations.append(relation)
        except (ValidationError, ValueError) as exc:
            errors.append({"relation": index, "reason": "关系或引用未通过校验，不代表没有关系",
                           "fields": validation_feedback(exc) if isinstance(exc, ValidationError) else [],
                           "constraint": "record_schema" if isinstance(exc, ValidationError) else str(exc)})
            if isinstance(row, dict) and isinstance(row.get("source"), str) and isinstance(row.get("target"), str):
                failed.add(pair_key(row["source"], row["target"]))
    grouped = {}
    for relation in relations:
        grouped.setdefault(pair_key(relation["source"], relation["target"]), []).append(relation)
    seen, pending = set(), {}
    for row in pair_rows:
        try:
            verdict = PairVerdict.model_validate(row)
            key = pair_key(verdict.source, verdict.target)
            if key not in known or key in seen:
                raise ValueError("Unknown or repeated pair")
            seen.add(key)
            if key in failed or (verdict.status == "supported") != bool(grouped.get(key)):
                raise ValueError("Pair verdict contradicts validated relations")
            pending[key] = verdict
        except (ValidationError, ValueError) as exc:
            errors.append({"pair": row.get("source") if isinstance(row, dict) else None,
                           "reason": "项目对状态未通过校验",
                           "fields": validation_feedback(exc) if isinstance(exc, ValidationError) else [],
                           "constraint": "record_schema" if isinstance(exc, ValidationError) else str(exc)})
            if isinstance(row, dict) and isinstance(row.get("source"), str) and isinstance(row.get("target"), str):
                failed.add(pair_key(row["source"], row["target"]))
    for key, verdict in pending.items():
        if key in failed:
            continue
        known[key].update(status=verdict.status, reason=verdict.reason)
        state["relations"] = [r for r in state["relations"] if pair_key(r["source"], r["target"]) != key]
        state["relations"].extend(grouped.get(key, []))
    for key in failed:
        if key in known and known[key]["status"] not in {"supported", "insufficient"}:
            known[key].update(status="failed", reason="关系或引用校验失败，尚未得出结论")
    return errors


def coverage(state, attempts, cached=False):
    delivery = state.get("delivery") or {}
    examined = sum(p["status"] in {"supported", "insufficient"} for p in state["pairs"])
    complete = bool(delivery) or examined == len(state["pairs"])
    return {"status": "complete" if complete else "partial",
            "completion_basis": "selected_findings" if delivery else "all_pairs" if complete else None,
            "summary": delivery.get("summary", ""), "open_questions": delivery.get("open_questions", []),
            "examined_pairs": examined, "reused_facts": state.get("reused_facts"),
            "scope": [r["name"] for r in state["repositories"]], "pairs": deepcopy(state["pairs"]),
            "files_read": len({(d["repo_id"], d.get("commit"), d.get("path")) for d in state["documents"]}),
            "model_attempts": attempts, "model_attempt_limit": state.get("model_attempt_limit", 20),
            "cached": cached, "research_tasks": task_reports(state)}


def outcome(state, attempts, cached=False):
    base = deepcopy(state.get("base_atlas") or {})
    items = {item["repo_id"]: item for item in base.get("understandings", [])}
    for id, item in state["items"].items():
        old = items.get(id, {})
        items[id] = {**item, "facts": list({f["id"]: f for f in [*old.get("facts", []), *item["facts"]]}.values())}
    done = {pair_key(p["source"], p["target"]) for p in state["pairs"] if p["status"] in {"supported", "insufficient"}}
    relations = [r for r in base.get("relations", []) if pair_key(r["source"], r["target"]) not in done]
    relations = list({r["id"]: r for r in [*relations, *state["relations"]]}.values())
    report = coverage(state, attempts, cached)
    key = digest([VERSION, state["question"], list(items.values()), relations, report])
    return {**base, "id": key, "scope": digest(report["scope"]), "status": report["status"], "model": state["model"],
            "created_at": now(), "checked_at": now(), "understandings": list(items.values()), "relations": relations,
            "deep_dive": report, "warnings": list(dict.fromkeys([*base.get("warnings", []), *state["warnings"]])),
            "relation_decisions": [r for r in base.get("relation_decisions", [])
                                   if pair_key(r["source"], r["target"]) not in done],
            "metrics": {"repositories": len(items), "facts": sum(len(i["facts"]) for i in items.values()),
                        "relations": len(relations), "model_calls": attempts, "cached_repositories": len(items),
                        "map_cache_hit": cached, "elapsed_seconds": 0}}


def answer(state, report, *, failure=""):
    names = {r["id"]: r["name"] for r in state["repositories"]}
    kinds = {"same_problem": "功能重叠", "complements": "潜在组合", "integrates": "声明依赖"}
    lines = ["## 深挖中断" if failure else "## 深挖结果", ""]
    if failure:
        lines += [failure, ""]
        if not report["examined_pairs"]:
            lines += ["本轮尚未产出关系分析，不代表这些项目没有联系。", ""]
        lines += ["点击继续可复用已有材料和目录，从断点重试；不会自动发起新请求。", ""]
    if report.get("cached"):
        lines += ["已复用相同材料与问题的完成结果，未重新执行材料分析。", ""]
    if report.get("summary"):
        lines += [report["summary"], ""]
    for relation in state["relations"]:
        if relation.get("design_question"):
            lines += ["### " + relation["design_question"], ""]
        lines += [f"**{names[relation['source']]} · {names[relation['target']]}**（{kinds[relation['kind']]}）",
                  relation["claim"], "边界：" + relation["distinction"], ""]
        if relation.get("significance"):
            lines += ["**值得关注：** " + relation["significance"], ""]
    for pair in state["pairs"]:
        if pair["status"] == "unexamined" and (failure or report.get("completion_basis") == "selected_findings"):
            continue
        if pair["status"] != "supported":
            label = {"insufficient": "证据不足", "unexamined": "尚未分析", "failed": "分析未通过校验"}[pair["status"]]
            reason = pair['reason'] if pair['reason'] != label else ""
            lines.append(f"- {names[pair['source']]} / {names[pair['target']]}：{label}。{reason}")
    if report.get("open_questions"):
        lines += ["", "### 可继续探讨", *["- " + question for question in report["open_questions"]]]
    if report.get("completion_basis") == "selected_findings":
        lines += ["", f"本轮重点分析 {report['examined_pairs']}/{len(report['pairs'])} 组项目，未展开的配对不代表没有关联。"]
    reused = f"复用 {report['reused_facts']} 条已有事实；" if report.get("reused_facts") is not None else ""
    lines += ["", f"{reused}本任务补读 {report['files_read']} 份文件；本轮模型实际请求 {report['model_attempts']} 次。"
              "关系依据可在图谱连线详情查看；静态阅读不等于运行验证。"]
    return "\n".join(lines)
