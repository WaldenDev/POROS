"""Bounded model views over durable investigation material; no network or model calls."""

from copy import deepcopy
from itertools import zip_longest
import json
import re

from poros_api.knowledge.atlas_sources import digest
from poros_api.research.deep_contracts import DeepAction, DeepFact, DeepRelation, LineFact, PairVerdict
from poros_api.research.deep_sources import DeepSourceError
from poros_api.research.deep_feedback import action_arguments

MAX_CONTEXT_CHARS = 96000
PAGE_SIZE = 20


def serialized(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def window_id(doc):
    return "window:" + digest([doc["repo_id"], doc["id"], doc.get("commit"),
                               doc["start_line"], doc.get("end_line"), doc["text"]])[:24]


def prepare_context(state):
    for doc in state["documents"]:
        doc.setdefault("window_id", window_id(doc))
    for item in state.setdefault("code_navigation", []):
        item.setdefault("reference", "navigation:" + digest(item)[:24])


def reading_view(doc):
    return {**{key: value for key, value in doc.items() if key != "text"},
            "numbered_text": "".join(f"{line}: {text}" for line, text in
                                     enumerate(doc["text"].splitlines(keepends=True), doc["start_line"]))}


def remember_reading(state, doc, *, activate=True):
    doc = {**doc, "window_id": window_id(doc)}
    if not any(old["window_id"] == doc["window_id"] for old in state["documents"]):
        state["documents"].append(doc)
    active = state.setdefault("active_window_ids", [])
    if activate and doc["window_id"] not in active:
        active.append(doc["window_id"])


def remember_navigation(state, result):
    result = deepcopy(result)
    result["reference"] = "navigation:" + digest({k: v for k, v in result.items()
                                                if k not in {"snapshot_reused", "reference"}})[:24]
    entries = state.setdefault("code_navigation", [])
    entries[:] = [item for item in entries if item.get("reference") != result["reference"]]
    entries.append(result)
    return result["reference"]


def cached_navigation(state, action, revision):
    if action.tool not in {"repo_map", "search_code"}:
        return None
    arguments = action_arguments(action)
    for item in reversed(state.get("code_navigation", [])):
        if (item.get("repo_id") == revision["repo_id"] and item.get("commit") == revision["commit"]
                and item.get("tool") == action.tool and item.get("request") == arguments):
            return deepcopy(item)
    return None


def known_file_owners(state, path):
    owners = {doc["repo_id"] for doc in state["documents"] if doc["path"] == path}
    for key, listing in state["directories"].items():
        if any(e.get("type") == "file" and e.get("path") == path for e in listing["entries"]):
            owners.add(key.split(":", 1)[0])
    for item in state.get("code_navigation", []):
        result = item.get("result", {})
        entries = [*result.get("files", []), *result.get("matches", []), result.get("symbol", {})]
        if result.get("path") == path or any(isinstance(e, dict) and e.get("path") == path for e in entries):
            owners.add(item["repo_id"])
    return sorted(owners)


def _entries(state, section):
    if section == "readings":
        return [(doc["window_id"], doc) for doc in state["documents"]]
    if section == "navigation":
        return [(item["reference"], item) for item in state.get("code_navigation", [])]
    return [(fact["id"], fact) for item in state["items"].values() for fact in item["facts"]]


def _descriptor(ref, value, section):
    if section == "readings":
        keys = ("repo_id", "path", "commit", "start_line", "end_line")
    elif section == "navigation":
        keys = ("repo_id", "tool", "commit", "request")
    else:
        keys = ("repo_id", "kind", "claim")
    return {"reference": ref, **{key: value[key] for key in keys if key in value}}


def catalog(state, section, *, offset=0, query="", repo_id=""):
    terms = re.findall(r"[\w]+", query.casefold())
    entries = [(ref, value) for ref, value in _entries(state, section)
               if not repo_id or value.get("repo_id") == repo_id]
    if terms:
        entries = [(ref, value) for ref, value in entries
                   if any(term in serialized(_descriptor(ref, value, section)).casefold() for term in terms)]
    page = entries[offset:offset + PAGE_SIZE]
    return {"section": section, "items": [_descriptor(ref, value, section) for ref, value in page],
            "total": len(entries), "offset": offset,
            "next_offset": offset + len(page) if offset + len(page) < len(entries) else None}


def recall_context(state, action):
    prepare_context(state)
    if action.repo_id and action.repo_id not in state["items"]:
        raise DeepSourceError("unknown_repository")
    if not action.references:
        result = catalog(state, action.section, offset=action.offset, query=action.query, repo_id=action.repo_id)
    else:
        available = {ref: (section, value) for section in ("readings", "navigation", "facts")
                     for ref, value in _entries(state, section)
                     if not action.repo_id or value.get("repo_id") == action.repo_id}
        missing = [ref for ref in action.references if ref not in available]
        if missing:
            raise DeepSourceError("unknown_context_reference", details={"missing": missing,
                                  "hint": "Use the context catalog for this investigation; other sessions are not accessible."})
        # Full objects remain in the checkpoint. Referenced objects get first priority in the next view.
        result = {"references": list(dict.fromkeys(action.references)),
                  "items": [_descriptor(ref, available[ref][1], available[ref][0]) for ref in action.references]}
    state["context_recall"] = result
    return result


def _rank(values, terms, *, preferred=(), ref_key="id"):
    def score(pair):
        index, value = pair
        text = serialized(value).casefold()
        return (value.get(ref_key) in preferred, sum(term in text for term in terms), index)
    return [value for _, value in sorted(enumerate(values), key=score, reverse=True)]


def build_context(state, remaining_attempts, *, max_chars=MAX_CONTEXT_CHARS,
                  action_schema=DeepAction, role="coordinator", research_reports=None):
    prepare_context(state)
    recall = state.get("context_recall", {})
    recent_facts = [ref for entry in state["history"][-3:] for ref in entry.get("fact_ids", [])]
    reported_facts = [ref for task in research_reports or [] for ref in task.get("fact_ids", [])]
    preferred = [*recall.get("references", []), *state.get("active_window_ids", []), *recent_facts, *reported_facts]
    history = deepcopy(state["history"][-8:])
    for entry in history:
        if entry.get("tool") == "delegate" and "tasks" in entry:
            entry["tasks"] = [{k: task[k] for k in ("id", "status") if k in task} for task in entry["tasks"]]
    terms = set(re.findall(r"[a-zA-Z_][a-zA-Z_0-9]{2,}", state["question"] + " " + state.get("focus", "")))
    terms = {term.casefold() for term in terms} - {"the", "and", "for", "from", "with", "what", "how"}
    projects = [{"repo_id": id, "name": repo["name"], "revision": state["revisions"].get(id),
                 "facts": [], "unknowns": state["items"][id]["unknowns"]}
                for id, repo in ((r["id"], r) for r in state["repositories"])]
    prompt = {"question": state["question"], "current_focus": state.get("focus", ""),
              "agent_role": role, "research_question": state.get("research_question", state["question"]),
              "research_tasks": research_reports or [],
              "remaining_attempts": remaining_attempts, "projects": projects, "pairs": state["pairs"],
              "code_capabilities": state.get("code_capabilities", {}),
              "directories": {}, "recent_reading_windows": [], "code_navigation": [],
              "tool_history": history, "context_catalog": {}, "recalled_context": recall,
              "stored_materials": state.get("stored_materials", {}),
              "output_schema": action_schema.model_json_schema(),
              "record_schemas": {"facts": LineFact.model_json_schema(), "legacy_facts": DeepFact.model_json_schema(),
                                 "relations": DeepRelation.model_json_schema(), "pairs": PairVerdict.model_json_schema()},
              "context_policy": {"max_chars": max_chars, "unit": "serialized_characters_not_tokens",
                                 "omitted_material": "Retained in this investigation. Use recall_context; omission is not absence."}}

    if role == "researcher":
        prompt["delivery_phase"] = "report_now" if remaining_attempts <= 1 else "investigate"
        if remaining_attempts <= 1:
            prompt["output_schema"]["properties"]["tool"]["enum"] = ["finish"]

    def add(target, value, limit=max_chars):
        target.append(value)
        if len(serialized(prompt)) > limit:
            target.pop()
            return False
        return True

    # Bounded catalogs make omitted material discoverable, including pre-upgrade checkpoints.
    for section in ("readings", "navigation", "facts"):
        prompt["context_catalog"][section] = catalog(state, section)
    if len(serialized(prompt)) > max_chars:
        raise DeepSourceError("context_metadata_limit")
    readings = _rank(state["documents"], terms, preferred=preferred, ref_key="window_id")
    navigation = _rank(state.get("code_navigation", []), terms, preferred=preferred, ref_key="reference")
    latest_navigation = {item["repo_id"]: item["reference"] for item in state.get("code_navigation", [])}
    facts = _rank([f for item in state["items"].values() for f in item["facts"]], terms, preferred=preferred)
    by_repo = {project["repo_id"]: project["facts"] for project in projects}
    ranked = [[f for f in facts if f["repo_id"] == id] for id in by_repo]
    balanced = [f for batch in zip_longest(*ranked) for f in batch if f is not None]
    # Findings are the handoff contract. Admit their evidence before raw source windows,
    # alternating projects so a long first project's quotes cannot starve other projects.
    for fact in balanced:
        if fact["id"] in preferred:
            add(by_repo[fact["repo_id"]], fact, max_chars - 12000)
    for fact in balanced:
        target = by_repo[fact["repo_id"]]
        if fact["id"] not in preferred and len(target) < 8:
            add(target, fact, max_chars - 22000)
    # Keep reading windows whole and leave room for navigation feedback.
    for doc in readings:
        if doc["window_id"] in preferred or doc is state["documents"][-1]:
            add(prompt["recent_reading_windows"], reading_view(doc), max_chars - 22000)
    for item in navigation:
        # Comparing projects should not hide B's map as soon as A is inspected.
        if item["reference"] in preferred or item["reference"] == latest_navigation.get(item["repo_id"]):
            add(prompt["code_navigation"], item, max_chars - 14000)
    for doc in readings:
        if doc["window_id"] not in {d["window_id"] for d in prompt["recent_reading_windows"]} and len(prompt["recent_reading_windows"]) < 6:
            add(prompt["recent_reading_windows"], reading_view(doc), max_chars - 4000)
    for key, listing in reversed(list(state["directories"].items())):
        prompt["directories"][key] = listing
        if len(serialized(prompt)) > max_chars - 2000:
            del prompt["directories"][key]
    # Chronological windows keep existing consumers predictable; relevance only selects membership.
    order = {doc["window_id"]: i for i, doc in enumerate(state["documents"])}
    prompt["recent_reading_windows"].sort(key=lambda doc: order[doc["window_id"]])
    visible = {"readings": [doc["window_id"] for doc in prompt["recent_reading_windows"]],
               "navigation": [item["reference"] for item in prompt["code_navigation"]],
               "facts": [f["id"] for project in projects for f in project["facts"]]}
    prompt["context_policy"]["omitted_counts"] = {
        section: len(_entries(state, section)) - len(visible[section]) for section in visible}
    prompt["context_policy"]["recall_not_inlined"] = [ref for ref in preferred
        if not any(ref in refs for refs in visible.values())]
    if len(serialized(prompt)) > max_chars:
        raise DeepSourceError("context_metadata_limit")
    state.setdefault("context_views", []).append({"step": len(state["history"]), "visible": visible,
        "focus": state.get("focus", ""), "remaining_attempts": remaining_attempts,
        "serialized_chars": len(serialized(prompt)), "omitted_counts": prompt["context_policy"]["omitted_counts"]})
    return prompt
