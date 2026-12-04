"""Local evidence reuse at a pinned revision, never branch messages or conclusions."""

from copy import deepcopy
import re

from poros_api.research.deep_context import remember_reading
from poros_api.research.deep_sources import DeepSourceError


def _scope(state, repo_id, library):
    repo = next((r for r in state["repositories"] if r["id"] == repo_id), None)
    if repo is None:
        raise DeepSourceError("repository_outside_task")
    documents = {d["id"]: d for d in library.documents(repo_id)
                 if d["name"].casefold() == repo["name"].casefold()}
    revision = state["revisions"].get(repo_id)
    if revision is None:
        baseline = library.dossier(repo.get("baseline_dossier_id", ""))
        if not baseline or baseline["kind"] != "baseline":
            return repo, None, {}
        identity = baseline["understanding"]
        if identity["repo_id"] != repo_id or identity["name"].casefold() != repo["name"].casefold():
            return repo, None, {}
        sources = baseline["reading_sources"]
        commits = {documents[s["document_version_id"]]["commit_sha"] for s in sources
                   if s["document_version_id"] in documents}
        if not sources or any(s["document_version_id"] not in documents for s in sources) or len(commits) != 1:
            return repo, None, {}
        commit = next(iter(commits))
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            return repo, None, {}
        revision = {"repo_id": repo_id, "name": repo["name"], "commit": commit}
    return repo, revision, {id: d for id, d in documents.items() if d["commit_sha"] == revision["commit"]}


def restore_evidence(state, library):
    """Hydrate a bounded, verified fact set without importing any investigation state."""
    terms = set(re.findall(r"[\w]+", state["question"].casefold()))
    state["stored_materials"] = {}
    for id, item in state["items"].items():
        repo, revision, documents = _scope(state, id, library)
        if not revision:
            continue
        candidates = library.focused_at_revision(id, repo["name"], revision["commit"])
        candidates.sort(key=lambda row: sum(t in (row["focus"] + " " + " ".join(f["claim"] for f in row["understanding"]["facts"])).casefold()
                                             for t in terms), reverse=True)
        seen = {f["id"] for f in item["facts"]}
        added = 0
        for dossier in candidates:
            for fact in dossier["understanding"]["facts"]:
                quote = fact["citation"]
                doc = documents.get(quote.get("document_version_id"))
                if (fact["id"] in seen or fact["repo_id"] != id or not doc
                        or quote.get("commit") != revision["commit"]
                        or quote["url"].split("#L", 1)[0] != doc["url"]):
                    continue
                try:
                    original = library.read_document(doc["id"], quote["start_line"], quote["end_line"])
                    if not quote["excerpt"] or quote["excerpt"] not in original["text"]:
                        continue
                except (OSError, ValueError, KeyError):
                    continue
                item["facts"].append(deepcopy(fact))
                seen.add(fact["id"])
                added += 1
                if added >= 24:
                    break
            if added >= 24:
                break
        state["stored_materials"][id] = {"commit": revision["commit"], "documents": len(documents),
                                          "facts_restored": added, "tool": "recall_context", "section": "library"}


def recall_library(state, action, library, sources):
    repo, revision, documents = _scope(state, action.repo_id, library)
    if revision is None:
        raise DeepSourceError("library_revision_unavailable", details={
            "hint": "No pinned local version is available. Locate this project's source first."})
    ordered = sorted((d for d in documents.values() if d["kind"] in {"readme", "code", "documentation"}),
                     key=lambda d: (d["path"], d["completeness"] != "complete", d["id"]))
    if not action.files and not action.references:
        terms = action.query.casefold().split()
        matches = [d for d in ordered if not terms or any(t in d["path"].casefold() for t in terms)]
        page = matches[action.offset:action.offset + 20]
        result = {"section": "library", "repo_id": repo["id"], "commit": revision["commit"],
                  "items": [{"reference": d["id"], "path": d["path"], "kind": d["kind"],
                             "completeness": d["completeness"]} for d in page], "total": len(matches),
                  "offset": action.offset,
                  "next_offset": action.offset + len(page) if action.offset + len(page) < len(matches) else None}
        state["context_recall"] = result
        return result
    if action.files and action.references:
        raise DeepSourceError("library_choose_files_or_references")
    requests = [(documents.get(ref), 1, None) for ref in action.references]
    for file in action.files:
        requests.append((next((d for d in ordered if d["path"] == file.path and d["completeness"] == "complete"), None),
                         file.start_line, file.end_line))
    if any(doc is None or doc["completeness"] != "complete" for doc, _, _ in requests):
        raise DeepSourceError("library_document_outside_revision", details={
            "hint": "Choose a complete document from this project's pinned local catalog."})
    if len(state["documents"]) + len(requests) > 48:
        raise DeepSourceError("reading_window_limit")
    state["active_window_ids"] = []
    for doc, start, end in requests:
        original = library.read_document(doc["id"])
        window = sources.archive_read(revision, doc["path"], original["text"], doc["fetched_at"], start, end)
        remember_reading(state, {**window, "repo_id": repo["id"]})
    return {"section": "library", "repo_id": repo["id"], "files_read": len(requests),
            "references": state["active_window_ids"], "local_only": True}
