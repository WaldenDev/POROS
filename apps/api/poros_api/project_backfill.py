"""Explicit maintenance of an existing graph; no discovery, chat or relation generation."""

import argparse
from copy import deepcopy
import json
from time import monotonic

from pydantic import ValidationError

from poros_api.knowledge.atlas_sources import digest
from poros_api.knowledge.atlas_store import AtlasStore
from poros_api.exploration.explorer import cached
from poros_api.sessions.explorer_session_store import ExplorerSessionStore
from poros_api.infra.github_client import GitHubProviderError
from poros_api.knowledge.graph_admission import REASONS
from poros_api.infra.llm import LLMProviderError
from poros_api.infra.llm_resilience import call_context
from poros_api.knowledge.readme_baseline import BaselineReader, BaselineUnavailable, ReadingBudget, baseline_summary


def archived_snapshot(library, repo):
    record = next((d for d in library.documents(repo["id"]) if d["kind"] == "readme"
                   and d["completeness"] == "complete" and d["name"].casefold() == repo["name"].casefold()), None)
    if not record:
        return None
    doc = library.read_document(record["id"])
    source = {"id": repo["id"] + ":readme:full", "kind": "readme", "text": doc["text"],
              "path": doc["path"], "commit": doc["commit_sha"], "url": doc["url"], "start_line": 1}
    body = {"repo_id": repo["id"], "name": repo["name"], "documents": [source]}
    return {**body, "hash": digest(body), "fetched_at": doc["fetched_at"], "full_documents": [source], "warnings": []}


def backfill(session_id, sessions, reader, report=print):
    original = sessions.get(session_id)
    if not original or not original["view"].get("graph"):
        raise ValueError("Session has no graph")
    if (original.get("latest_run") or {}).get("status") in {"queued", "running"}:
        raise ValueError("Session has an active task")
    view = deepcopy(original["view"])
    records, calls = [], []
    for repo in view["graph"]["repos"]:
        started = monotonic()
        budget = ReadingBudget()
        row = {"name": repo["name"], "status": "pending"}
        snapshot = None
        for attempt in range(2):
            try:
                with call_context(on_event=lambda e: calls.append(e)):
                    value = reader.verified(repo)
                    if not value:
                        local = next((d for d in reader.store.library.documents(repo["id"])
                                      if d["kind"] == "readme" and d["completeness"] == "complete"), None)
                        for old in reader.store.library.dossiers(repo["id"], kind="baseline", limit=100):
                            candidate = reader.verified({**repo, "baseline_dossier_id": old["id"]})
                            if candidate and local and any(s["document_version_id"] == local["id"] for s in candidate["reading_sources"]):
                                value = candidate
                                break
                    if not value:
                        snapshot = snapshot or archived_snapshot(reader.store.library, repo)
                        value = reader.read_snapshot(repo, snapshot, budget) if snapshot else reader.read(repo, budget)
                repo.update(baseline_dossier_id=value["id"], baseline_version=value["prompt_version"],
                            baseline_summary=baseline_summary(value))
                repo.pop("baseline_backfill", None)
                row.pop("reason", None)
                row.pop("message", None)
                row.update(status="ready", dossier_id=value["id"], facts=len(value["understanding"]["facts"]),
                           characters=value["reading"]["characters"], reused_local_source=bool(snapshot))
                break
            except (LLMProviderError, GitHubProviderError, OSError, ValueError) as exc:
                reason = str(exc) if isinstance(exc, BaselineUnavailable) else "model_error" if isinstance(exc, LLMProviderError) else "invalid_extraction" if isinstance(exc, ValidationError) else "source_error"
                row.update(reason=reason, message=REASONS.get(reason, "材料未完成"))
                repo["baseline_backfill"] = {"status": "pending", "reason": reason, "message": row["message"]}
                if reason not in {"model_error", "invalid_extraction", "invalid_citation"} or attempt:
                    break
                report({"name": repo["name"], "retry": reason})
        row.update(logical_calls=budget.used, seconds=round(monotonic()-started, 2))
        records.append(row)
        report(row)
    if all(row["status"] == "ready" for row in records):
        view["graph"]["warnings"] = [warning for warning in view["graph"].get("warnings", [])
                                     if warning != "部分 README 未能读取，相关判断仅使用已取得的证据。"]
    # CAS rejects concurrent edits. Append a version without touching messages, runs or old snapshots.
    revision = sessions.save_view(session_id, original["revision"], view, label="补全 README 档案")
    return {"session_id": session_id, "revision": revision, "projects": records,
            "model_attempts": sum(c["status"] == "requesting" for c in calls),
            "model_retries": sum(c["status"] == "retrying" for c in calls)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session_id")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    sessions = ExplorerSessionStore()
    original = sessions.get(args.session_id)
    if not original:
        parser.error("Session not found")
    if not args.apply:
        print(json.dumps({"apply": False, "repositories": [r["name"] for r in original["view"]["graph"]["repos"]]}, ensure_ascii=False))
        return
    result = backfill(args.session_id, sessions, BaselineReader(AtlasStore(), cached),
                      report=lambda row: print(json.dumps(row, ensure_ascii=False), flush=True))
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
