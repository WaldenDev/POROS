import json
import unittest
from copy import deepcopy
from threading import Event
from unittest.mock import patch

from poros_api.explorer_agent import AgentRequest, Message, run_agent
from poros_api.explorer_filters import SearchFilters
from poros_api.explorer_search_intent import IntentPlanningError, recognize_search_intent
from poros_api.llm import LLMProviderError


class IntentTests(unittest.TestCase):
    def parse(self, responses, filters=None, messages=None):
        report = {}
        with patch("poros_api.explorer_search_intent.request_llm_json", side_effect=responses) as model:
            intent = recognize_search_intent(messages or [Message(role="user", content="找 coding agent，保留8个，深读2个")],
                                             [], filters, report=report)
        return intent, report, model

    def plan(self, **updates):
        return {"objective": "coding agent", "candidate_limit": 8, "deep_read_limit": 2,
                "queries": [{"query": "coding agent"}], **updates}

    def test_representation_repair_needs_only_one_call_and_does_not_mutate_input(self):
        raw = self.plan(candidate_limit="8", deep_read_limit="2", criteria="核实持久化机制", exclusions=None,
                        hard_filters={"min_stars": "1000"}, queries=["coding agent", {"query": "agent memory", "filters": None}])
        original = deepcopy(raw)
        intent, report, model = self.parse([raw])
        self.assertEqual(raw, original)
        self.assertEqual((intent.candidate_limit, intent.deep_read_limit), (8, 2))
        self.assertEqual(intent.hard_filters.min_stars, 1000)
        self.assertEqual(intent.criteria, ["核实持久化机制"])
        self.assertEqual(report["model_calls"], 1)
        self.assertTrue(report["normalizations"])
        self.assertEqual(model.call_count, 1)

    def test_missing_semantics_get_one_targeted_repair(self):
        intent, report, model = self.parse([{"queries": []}, self.plan()])
        self.assertEqual(intent.objective, "coding agent")
        self.assertEqual(report["status"], "repaired")
        self.assertEqual(report["model_calls"], 2)
        repair = json.loads(model.call_args_list[1].args[1])["repair"]
        self.assertIn({"location": ["objective"], "type": "missing"}, repair["validation_errors"])
        self.assertEqual(repair["previous_output"], {"queries": []})

    def test_invalid_constraints_not_silently_removed(self):
        report = {}
        raw = self.plan(hard_filters={"min_stars": "a lot"})
        with patch("poros_api.explorer_search_intent.request_llm_json", return_value=raw) as model:
            with self.assertRaises(IntentPlanningError):
                recognize_search_intent([Message(role="user", content="至少一千星")], [], report=report)
        self.assertEqual(model.call_count, 2)
        self.assertEqual(report["status"], "invalid")
        self.assertNotIn("a lot", json.dumps(report))

    def test_ui_override_is_applied_before_validation_without_erasing_other_fields(self):
        intent, _, model = self.parse([self.plan(hard_filters={"min_stars": "bad", "language": "Python"})],
                                     SearchFilters(min_stars=0))
        self.assertEqual(intent.hard_filters, SearchFilters(min_stars=0, language="Python"))
        self.assertEqual(model.call_count, 1)

    def test_network_failure_is_not_retried_as_validation(self):
        report = {}
        with patch("poros_api.explorer_search_intent.request_llm_json", side_effect=LLMProviderError("private body")) as model:
            with self.assertRaises(LLMProviderError):
                recognize_search_intent([], [], report=report)
        self.assertEqual(model.call_count, 1)
        self.assertEqual(report["status"], "failed")
        self.assertNotIn("private", json.dumps(report))

    def test_query_dedup_preserves_distinct_filter_experiments(self):
        intent, report, _ = self.parse([self.plan(queries=[{"query": "coding   agent"},
                         {"query": "CODING agent"}, {"query": "coding agent", "filters": {"min_stars": 100}}])])
        self.assertEqual(len(intent.queries), 2)
        self.assertEqual(report["duplicate_queries_removed"], 1)

    def test_search_qualifiers_are_not_silently_stripped(self):
        with self.assertRaises(IntentPlanningError):
            self.parse([self.plan(queries=[{"query": "agent stars:>500"}])] * 2)

    def test_boolean_is_not_a_candidate_limit(self):
        with self.assertRaises(IntentPlanningError):
            self.parse([self.plan(candidate_limit=True)] * 2)

    def test_followup_retains_user_turns_for_contextual_rewrite(self):
        turns = [Message(role="user", content="找自动科研项目，不要论文列表"),
                 Message(role="assistant", content="可以考虑一千星以上"),
                 Message(role="user", content="不设星标门槛，只看实验迭代，不要端到端写论文")]
        _, _, model = self.parse([self.plan()], messages=turns)
        prompt = json.loads(model.call_args.args[1])
        self.assertEqual(prompt["conversation"], [m.model_dump() for m in turns])
        self.assertIn("Assistant suggestions", model.call_args.args[0])

    def test_agent_does_not_spend_outer_budget_retrying_invalid_intent(self):
        state = {}
        previous = {"graph": {"repos": [{"id": "a", "name": "sample/agent"}], "edges": []}}
        with patch("poros_api.explorer_agent.request_llm_json", return_value={"tool": "search"}) as agent, \
                patch("poros_api.explorer_search_intent.request_llm_json", return_value={}) as planner, \
                patch("poros_api.explorer_search.explorer.explore") as search:
            run_agent(AgentRequest(messages=[{"role": "user", "content": "找记忆项目"}]),
                      lambda **v: state.update(v), Event(), previous)
        self.assertEqual(agent.call_count, 1)
        self.assertEqual(planner.call_count, 2)
        search.assert_not_called()
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["graph"], previous["graph"])
        self.assertEqual(state["intent_report"]["model_calls"], 2)
        self.assertEqual(state["checkpoint"]["intent_report"]["status"], "invalid")
