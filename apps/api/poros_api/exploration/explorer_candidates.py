"""Per-exploration candidate retention and bounded graph projection."""

from copy import deepcopy
from dataclasses import asdict

from pydantic import BaseModel, ConfigDict, Field

from poros_api.exploration.search_agent import QuerySpec, SearchObservation, fuse_results


class CandidateSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repositories: list[str] = Field(min_length=1, max_length=12)


def followup_candidates(graph, head):
    """Reuse only the session head's pool belonging to the current map, including legacy checkpoints."""
    saved = (head or {}).get("checkpoint") or {}
    old_graph = (head or {}).get("graph")
    if not graph or not old_graph or saved.get("version") != 1:
        return None

    def identity(value):
        return (sorted(r["name"].casefold() for r in value.get("repos", [])),
                value.get("query"), value.get("filters"))

    if identity(graph) != identity(old_graph):
        return None
    return deepcopy(saved.get("candidate_pool") or (saved.get("search") or {}).get("pool"))


class CandidatePool:
    def __init__(self, graph=None, limit=12, candidate_filter=None):
        self.limit = limit
        self.candidate_filter = candidate_filter
        self.graph = deepcopy(graph)
        self.observations = []
        self.edges = []
        self.seen_queries = set()
        if graph:
            self._append(graph, "previous-map", "Previous map")
            if graph.get("candidates"):
                self._append({"repos": graph["candidates"], "edges": graph.get("candidate_edges", [])},
                             "previous-candidates", "Retained README candidates")

    @property
    def names(self):
        return {r["name"].casefold() for o in self.observations for r in o.items}

    def _append(self, result, query, purpose):
        # GitHub names are case-insensitive. Preserve the first canonical spelling.
        canonical = {r["name"].casefold(): r["name"] for o in self.observations for r in o.items}
        items, seen = [], set()
        for repo in result.get("repos", []):
            key = repo["name"].casefold()
            if key not in seen:
                items.append({**repo, "name": canonical.get(key, repo["name"])})
                seen.add(key)
        self.observations.append(SearchObservation(
            spec=QuerySpec(lane=purpose or query, terms=[query], reason=purpose),
            query=query, result_count=len(items), items=items,
        ))
        self.edges.extend(result.get("edges", []))

    def merge(self, result, query, purpose="", replace=False):
        before = self.names
        incoming = {r["name"].casefold() for r in result.get("repos", [])
                    if not self.candidate_filter or self.candidate_filter(r)}
        added = len(incoming - before)
        # An empty search is an observation, not an instruction to delete the map.
        if not incoming:
            return {"added": 0, "duplicates": 0, "pool_count": len(before), "replaced": False}
        if replace:
            self.observations, self.edges = [], []
        self._append(result, query, purpose)
        self._project(result, self.candidates()[:self.limit])
        return {"added": len(incoming) if replace else added,
                "duplicates": 0 if replace else len(incoming) - added,
                "pool_count": len(self.names), "replaced": replace}

    def _project(self, result, repos):
        ids = {r["id"] for r in repos}
        edges, seen = [], set()
        for edge in self.edges:
            key = (edge["source"], edge["target"], edge["kind"])
            if key not in seen and edge["source"] in ids and (
                edge["target"] in ids or edge["kind"] == "github_topic"
            ):
                edges.append(edge)
                seen.add(key)
        self.graph = {**result, "repos": repos, "edges": edges}

    def select(self, names):
        candidates = {r["name"].casefold(): r for r in self.candidates()}
        keys = list(dict.fromkeys(n.casefold() for n in names))
        if not 1 <= len(keys) <= self.limit or any(k not in candidates for k in keys):
            raise ValueError("Select only recalled candidates within the user's candidate limit")
        self._project(self.graph or {}, [candidates[k] for k in keys])
        return self.graph

    def candidates(self):
        pins = {r["id"]: {key: r[key] for key in ("baseline_dossier_id", "baseline_version") if key in r}
                for r in (self.graph or {}).get("repos", [])}
        return [{**r, **pins.get(r["id"], {})} for r in fuse_results(self.observations, len(self.names))
                if not self.candidate_filter or self.candidate_filter(r)]

    def filter_view(self):
        if self.graph is not None and self.candidate_filter:
            self._project(self.graph, [r for r in self.graph.get("repos", []) if self.candidate_filter(r)])

    def checkpoint(self):
        return {"observations": [asdict(o) for o in self.observations],
                "edges": deepcopy(self.edges), "seen_queries": sorted(self.seen_queries)}

    def restore(self, state, graph):
        self.observations = [SearchObservation(**{**o, "spec": QuerySpec(**o["spec"])})
                             for o in deepcopy(state["observations"])]
        self.edges = deepcopy(state["edges"])
        self.seen_queries = set(state["seen_queries"])
        self.graph = deepcopy(graph)
        self.filter_view()
