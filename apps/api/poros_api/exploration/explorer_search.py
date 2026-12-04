"""Bounded multi-query retrieval using the existing Explorer and search compiler."""

from time import monotonic
from datetime import datetime, timezone
from copy import deepcopy

from fastapi import HTTPException

from poros_api.exploration import explorer
from poros_api.exploration.explorer_candidates import CandidatePool
from poros_api.exploration.explorer_filters import apply_filters, matches_repo_filters
from poros_api.exploration.explorer_search_intent import SearchIntent, SearchLane, effective_filters
from poros_api.exploration.search_agent import QuerySpec, compile_github_query


class EnhancedSearch:
    def __init__(self, intent: SearchIntent, graph=None, pool=None):
        self.intent = intent
        self.pool = CandidatePool(graph, intent.candidate_limit, self.matches_intent)
        if pool is not None:
            self.pool.restore(pool.checkpoint(), graph)
            if intent.scope == "replace":
                self.pool.seen_queries.clear()
        self.pool.filter_view()
        self.history = []
        self.replace_pending = intent.scope == "replace"

    def matches_intent(self, repo):
        return matches_repo_filters(repo, self.intent.hard_filters)

    def snapshot(self):
        return {"intent": self.intent.model_dump(), "queries": self.history,
                "pool_count": len(self.pool.names),
                "visible_count": len((self.pool.graph or {}).get("repos", [])),
                "scope_pending": self.replace_pending}

    def checkpoint(self):
        return {"intent": self.intent.model_dump(), "history": deepcopy(self.history),
                "replace_pending": self.replace_pending, "pool": self.pool.checkpoint()}

    @classmethod
    def restore(cls, state, graph):
        search = cls(SearchIntent.model_validate(state["intent"]))
        search.pool.restore(state["pool"], graph)
        search.history = deepcopy(state["history"])
        search.replace_pending = state["replace_pending"]
        return search

    def run(self, lanes: list[SearchLane], cancel, on_result):
        failures, successes = [], 0
        for lane in lanes:
            if cancel.is_set():
                break
            filters = effective_filters(self.intent.hard_filters, lane.filters)
            query = compile_github_query(QuerySpec(lane=lane.purpose, terms=[lane.query], reason=lane.purpose))
            actual = apply_filters(query + " is:public", filters, datetime.now(timezone.utc).date())
            key = " ".join(actual.casefold().split())
            if key in self.pool.seen_queries:
                self.history.append({"query": actual, "skipped": "already_searched"})
                continue
            started = monotonic()
            try:
                result = explorer.explore(explorer.ExploreRequest(query=query, filters=filters))
            except HTTPException as exc:
                failures.append(exc)
                self.history.append({"query": actual, "filters": filters.model_dump(),
                                     "error": f"http_{exc.status_code}",
                                     "elapsed_seconds": round(monotonic() - started, 2)})
                continue
            if cancel.is_set():
                break
            self.pool.seen_queries.add(key)
            successes += 1
            result["query"] = self.intent.objective[:120]
            # The union is not constrained by any one lane's optional preferences.
            result["filters"] = self.intent.hard_filters.model_dump()
            stats = self.pool.merge(result, actual, lane.purpose, replace=self.replace_pending)
            if stats["replaced"]:
                self.replace_pending = False
            self.history.append({"query": actual, "purpose": lane.purpose, "filters": filters.model_dump(),
                                 "returned": len(result["repos"]), **stats,
                                 "elapsed_seconds": round(monotonic() - started, 2),
                                 "warnings": result.get("warnings", [])})
            on_result(self.pool.graph, self.snapshot())
        if failures and not successes:
            raise failures[-1]
        return self.pool.graph
