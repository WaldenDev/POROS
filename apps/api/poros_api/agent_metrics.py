"""Observed execution counts only; no token, price or model-prose estimates."""


def call_counts(calls):
    unique = {call["call_id"]: call for call in calls if call.get("call_id")}
    attempts = [call.get("attempts_started", 0) for call in unique.values()]
    return {"requests": sum(n > 0 for n in attempts), "attempts": sum(attempts),
            "retries": sum(max(0, n - 1) for n in attempts)}


def run_metrics(record):
    if record.get("metrics_version") != 1:
        return None
    agent = record.get("model_calls", [])
    analyses = record.get("analysis_runs", {})
    atlas = [call for job in analyses.values() for call in job.get("model_calls", [])]
    checkpoint = record.get("checkpoint") or {}
    pool = checkpoint.get("candidate_pool") or (checkpoint.get("search") or {}).get("pool") or {}
    candidates = {r["name"].casefold() for observation in pool.get("observations", [])
                  for r in observation.get("items", []) if r.get("name")}
    displayed = {r["name"].casefold() for r in (record.get("graph") or {}).get("repos", []) if r.get("name")}
    materials = {r["name"].casefold() for r in (record.get("atlas") or {}).get("understandings", []) if r.get("name")}
    return {"version": 1, "model": call_counts(agent + atlas),
            "by_source": {"agent": call_counts(agent), "analysis": call_counts(atlas)},
            "steps": record.get("budget", {"used": 0, "limit": 10}),
            "projects": {"candidates": len(candidates | displayed), "displayed": len(displayed),
                         "with_materials": len(materials)},
            "partial": any(job.get("status") not in {"completed", "failed"} for job in analyses.values())}
