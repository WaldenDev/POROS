"""Turn a worker's delivery into archived, explicitly referenced findings."""

from poros_api.research.deep_evidence import record_facts
from poros_api.research.deep_sources import DeepSourceError


def accept_report(state, action, store):
    known = {f["id"] for item in state["items"].values() for f in item["facts"]}
    if not action.summary.strip() or not set(action.fact_ids) <= known:
        raise DeepSourceError("worker_report_needs_summary_and_known_facts")
    if action.relations or action.pairs or action.tasks:
        raise DeepSourceError("only_coordinator_can_publish_relations")
    if action.facts:
        raise DeepSourceError("worker_facts_need_finding", details={
            "hint": "Put each new fact inside findings[].facts, alongside the claim it supports. No facts were silently discarded."})
    if not action.findings and not action.open_questions:
        raise DeepSourceError("worker_report_needs_findings", details={
            "hint": "Submit findings [{claim, fact_ids, facts}] or explain missing evidence in open_questions. Existing facts are sufficient; new facts are not mandatory."})
    findings, errors = [], []
    for index, finding in enumerate(action.findings):
        if not set(finding.fact_ids) <= known:
            errors.append({"finding": index, "code": "unknown_fact"})
            continue
        result = record_facts(state, [f.model_dump() for f in finding.facts], store)
        known.update(result["fact_ids"])
        refs = list(dict.fromkeys([*finding.fact_ids, *result["fact_ids"]]))
        if result["rejected"] or not refs:
            errors.append({"finding": index, "code": "finding_evidence_required", "rejected": result["rejected"]})
            continue
        findings.append({"claim": finding.claim, "fact_ids": refs})
    if errors:
        # Valid facts are durable even if another citation needs correction; retries deduplicate them.
        raise DeepSourceError("worker_report_evidence_invalid", details={"errors": errors,
            "hint": "Correct only invalid findings. Valid facts were retained; reuse their IDs or resubmit the same citations."})
    return {"summary": action.summary.strip(), "findings": findings,
            "fact_ids": list(dict.fromkeys(ref for f in findings for ref in f["fact_ids"])),
            "evidence_status": "grounded" if findings else "insufficient",
            "open_questions": action.open_questions}
