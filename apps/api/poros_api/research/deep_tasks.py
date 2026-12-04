"""Serializable research tasks and append-only evidence merging; no model calls."""

from copy import deepcopy

from poros_api.knowledge.atlas_sources import digest
from poros_api.research.deep_context import remember_navigation, remember_reading
from poros_api.research.deep_contracts import MAX_PROJECTS, ResearchTask
from poros_api.research.deep_sources import DeepSourceError

MAX_TASKS = MAX_PROJECTS * 2


def project_tasks(root, specs, *, fill_missing=False):
    """Expand group assignments into one scoped investigation per project."""
    assignments = {}
    for spec in specs:
        for id in spec.repo_ids:
            if id not in root["items"]:
                raise DeepSourceError("repository_outside_research")
            if id in assignments:
                raise DeepSourceError("duplicate_project_assignment", details={
                    "repo_id": id, "hint": "Combine this project's questions into one assignment."})
            assignments[id] = ResearchTask(question=spec.question, repo_ids=[id])
    if fill_missing:
        question = ("Investigate this project's design and implementation for: " + root["question"])[:500]
        for id in root["items"]:
            assignments.setdefault(id, ResearchTask(question=question, repo_ids=[id]))
    return list(assignments.values())


def task_id(spec):
    return "research:" + digest([spec.question.strip(), sorted(set(spec.repo_ids))])[:20]


def task_reports(state):
    fields = ("id", "question", "repo_ids", "status", "summary", "fact_ids",
              "findings", "evidence_status", "open_questions", "attempts", "stop_reason", "error")
    return [{key: deepcopy(task[key]) for key in fields if key in task}
            for task in state.get("research_tasks", {}).values()]


def create_task(root, spec):
    ids = set(spec.repo_ids)
    worker = {key: deepcopy(value) for key, value in root.items()
              if key not in {"research_tasks", "pending_research", "delivery"}}
    worker.update(question=spec.question.strip(), research_question=root["question"],
                  repositories=[repo for repo in worker["repositories"] if repo["id"] in ids],
                  items={key: item for key, item in worker["items"].items() if key in ids},
                  documents=[doc for doc in worker["documents"] if doc["repo_id"] in ids],
                  directories={key: value for key, value in worker["directories"].items()
                               if key.split(":", 1)[0] in ids},
                  revisions={key: value for key, value in worker["revisions"].items() if key in ids},
                  code_capabilities={key: value for key, value in worker.get("code_capabilities", {}).items()
                                     if key in ids},
                  code_navigation=[item for item in worker.get("code_navigation", []) if item["repo_id"] in ids],
                  code_repositories=[key for key in worker.get("code_repositories", []) if key in ids],
                  stored_materials={key: value for key, value in worker.get("stored_materials", {}).items() if key in ids},
                  base_atlas=None, history=[], warnings=[], relations=[], pairs=[],
                  context_views=[], context_recall={}, active_window_ids=[], focus=spec.question.strip())
    return {"id": task_id(spec), "question": spec.question.strip(), "repo_ids": sorted(ids),
            "status": "queued", "summary": "", "fact_ids": [], "open_questions": [],
            "attempts": 0, "state": worker}


def merge_task(root, task):
    """Workers add verified material, never publish final relationships or overwrite history."""
    state = task["state"]
    for id, revision in state["revisions"].items():
        old = root["revisions"].get(id)
        if old and (old["name"], old["commit"]) != (revision["name"], revision["commit"]):
            raise DeepSourceError("worker_revision_conflict")
        root["revisions"][id] = deepcopy(revision)
    for id, item in state["items"].items():
        known = {fact["id"] for fact in root["items"][id]["facts"]}
        root["items"][id]["facts"].extend(deepcopy(fact) for fact in item["facts"] if fact["id"] not in known)
    for doc in state["documents"]:
        remember_reading(root, deepcopy(doc), activate=False)
    for item in state.get("code_navigation", []):
        remember_navigation(root, item)
    root["directories"].update(deepcopy(state["directories"]))
    for id, capability in state.get("code_capabilities", {}).items():
        root.setdefault("code_capabilities", {}).setdefault(id, {}).update(deepcopy(capability))
    root["code_repositories"] = sorted(set(root.get("code_repositories", [])) | set(state.get("code_repositories", [])))
