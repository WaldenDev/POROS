import json
import unittest
from copy import deepcopy
from threading import Event
from unittest.mock import patch

from fastapi import HTTPException
from pydantic import ValidationError

from poros_api.explorer_candidates import CandidatePool
from poros_api.explorer_search import EnhancedSearch
from poros_api.explorer_search_intent import SearchIntent, SearchLane, effective_filters, recognize_search_intent
from poros_api.explorer_filters import SearchFilters
from poros_api.explorer_agent import Message


def graph(*names):
    return {"repos": [{"id": n.casefold(), "name": n, "stars": 100, "topics": ["agents"]} for n in names],
            "edges": [{"source": n.casefold(), "target": "topic:agents", "kind": "github_topic"} for n in names],
            "warnings": []}


class CandidateTests(unittest.TestCase):
    def test_empty_result_is_not_delete_or_reset(self):
        original = graph("a/one")
        pool = CandidatePool(original)
        stats = pool.merge(graph(), "missing", replace=True)
        self.assertEqual(pool.graph, original)
        self.assertEqual(stats["pool_count"], 1)
        self.assertFalse(stats["replaced"])

    def test_union_case_dedupe_and_no_input_mutation(self):
        first = graph("a/one", "b/two")
        before = deepcopy(first)
        pool = CandidatePool(first)
        stats = pool.merge(graph("A/ONE", "c/three"), "second")
        self.assertEqual(stats["added"], 1)
        self.assertEqual(stats["duplicates"], 1)
        self.assertEqual(len(pool.graph["repos"]), 3)
        self.assertEqual(len(pool.graph["edges"]), 3)
        self.assertEqual(first, before)

    def test_display_limit_does_not_destroy_pool(self):
        pool = CandidatePool(limit=2)
        pool.merge(graph("a/one", "b/two", "c/three"), "first")
        pool.merge(graph("d/four", "e/five"), "second")
        self.assertEqual(len(pool.names), 5)
        self.assertEqual(len(pool.graph["repos"]), 2)
        ids = {r["id"] for r in pool.graph["repos"]}
        self.assertTrue(all(e["source"] in ids for e in pool.graph["edges"]))
        pool.merge(graph("e/five"), "third")
        self.assertEqual(pool.graph["repos"][0]["name"], "e/five")

    def test_explicit_new_subject_replaces_only_when_nonempty(self):
        pool = CandidatePool(graph("a/old"))
        pool.merge(graph("b/new"), "new subject", replace=True)
        self.assertEqual(pool.names, {"b/new"})

    def test_select_from_hidden_pool_preserves_other_candidates(self):
        pool = CandidatePool(limit=1)
        pool.merge(graph("a/first", "b/relevant"), "first")
        result = pool.select(["B/relevant"])
        self.assertEqual(result["repos"][0]["name"], "b/relevant")
        self.assertEqual(len(pool.names), 2)
        before = deepcopy(result)
        for selection in (["fake/project"], ["a/first", "b/relevant"], []):
            with self.assertRaises(ValueError):
                pool.select(selection)
            self.assertEqual(pool.graph, before)


class EnhancementTests(unittest.TestCase):
    def intent(self, **values):
        return SearchIntent(objective="coding memory", queries=[{"query": "coding memory"}], **values)

    def test_structured_intent_preserves_requirements(self):
        message = Message(role="user", content="找 coding agent，最多10个，不要聊天壳，要核实跨会话记忆")
        with patch("poros_api.explorer_search_intent.request_llm_json", return_value={
            "objective": "personalized coding agents", "criteria": ["verify cross-session memory"],
            "exclusions": ["chat wrappers"], "candidate_limit": 10,
            "queries": [{"query": "coding agent"}, {"query": "coding memory"}],
        }) as model:
            intent = recognize_search_intent([message], [])
        self.assertEqual(intent.candidate_limit, 10)
        self.assertEqual(intent.exclusions, ["chat wrappers"])
        self.assertEqual(json.loads(model.call_args.args[1])["conversation"][0]["content"], message.content)
        self.assertIsNone(intent.hard_filters.min_stars)

    def test_hard_filters_cannot_be_relaxed_by_lane(self):
        filters = effective_filters(SearchFilters(min_stars=500, language="Python", pushed_days=90),
                                    SearchFilters(min_stars=0, language="Rust", pushed_days=365))
        self.assertEqual(filters, SearchFilters(min_stars=500, language="Python", pushed_days=90))
        with self.assertRaises(ValidationError):
            SearchLane(query="coding stars:>100")

    def test_complementary_queries_compile_readme_and_merge(self):
        search = EnhancedSearch(self.intent(candidate_limit=2))
        with patch("poros_api.explorer_search.explorer.explore", side_effect=[graph("a/one"), graph("b/two"), graph()]) as tool:
            result = search.run([SearchLane(query=q) for q in ["coding agent", "coding memory", "coding feedback"]], Event(), lambda *a: None)
        self.assertEqual(len(result["repos"]), 2)
        self.assertEqual([q["returned"] for q in search.history], [1, 1, 0])
        self.assertTrue(all("in:name,description,readme" in call.args[0].query for call in tool.call_args_list))
        self.assertIn("is:public", search.history[0]["query"])

    def test_identical_query_not_reissued_or_boosted(self):
        search = EnhancedSearch(self.intent())
        with patch("poros_api.explorer_search.explorer.explore", return_value=graph("a/one")) as tool:
            for _ in range(2):
                search.run([SearchLane(query="coding memory")], Event(), lambda *a: None)
        self.assertEqual(tool.call_count, 1)
        self.assertEqual(search.history[-1]["skipped"], "already_searched")
        self.assertEqual(len(search.pool.observations), 1)

    def test_partial_error_keeps_successful_lane(self):
        search = EnhancedSearch(self.intent())
        with patch("poros_api.explorer_search.explorer.explore", side_effect=[HTTPException(502, "secret"), graph("a/one")]):
            result = search.run([SearchLane(query=q) for q in ["coding agent", "coding memory"]], Event(), lambda *a: None)
        self.assertEqual(len(result["repos"]), 1)
        self.assertNotIn("secret", json.dumps(search.snapshot()))

    def test_previous_candidates_respect_new_hard_filters_on_merge(self):
        old = graph("a/old")
        new = graph("b/new")
        new["repos"][0]["stars"] = 1000
        search = EnhancedSearch(self.intent(hard_filters=SearchFilters(min_stars=500)), old)
        with patch("poros_api.explorer_search.explorer.explore", return_value=new):
            result = search.run(search.intent.queries, Event(), lambda *a: None)
        self.assertEqual([r["name"] for r in result["repos"]], ["b/new"])
        self.assertEqual(result["filters"]["min_stars"], 500)

    def test_total_failure_retains_old_map(self):
        search = EnhancedSearch(self.intent(), graph("a/old"))
        with patch("poros_api.explorer_search.explorer.explore", side_effect=HTTPException(502, "secret")), self.assertRaises(HTTPException):
            search.run(search.intent.queries, Event(), lambda *a: None)
        self.assertEqual(search.pool.graph["repos"][0]["name"], "a/old")

    def test_cancel_stops_remaining_queries(self):
        cancel = Event()
        search = EnhancedSearch(self.intent())
        with patch("poros_api.explorer_search.explorer.explore", return_value=graph("a/one")) as tool:
            search.run([SearchLane(query=q) for q in ["coding agent", "coding memory"]], cancel, lambda *a: cancel.set())
        self.assertEqual(tool.call_count, 1)
