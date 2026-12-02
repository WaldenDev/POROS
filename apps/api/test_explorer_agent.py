import json
import unittest
from threading import Event
from unittest.mock import patch
from fastapi import HTTPException

from poros_api.explorer_agent import AgentRequest, TOOL_LIMIT, run_agent
from poros_api.explorer_filters import SearchFilters
from poros_api.llm import LLMProviderError
from poros_api.explorer_search_intent import SearchIntent
from poros_api.explorer_prompt import PROMPT_VERSION, SYSTEM


class AgentTests(unittest.TestCase):
    def setUp(self):
        gate = patch("poros_api.explorer_agent.GraphAdmission.project", side_effect=lambda graph, **_: graph)
        gate.start()
        self.addCleanup(gate.stop)
        planner = patch("poros_api.explorer_agent.recognize_search_intent", return_value=SearchIntent(
            objective="coding agent memory", queries=[{"query": "coding agent memory"}],
        ))
        self.planner = planner.start()
        self.addCleanup(planner.stop)

    def payload(self):
        return AgentRequest(messages=[{"role": "user", "content": "寻找有长期记忆的 coding agent"}])

    def test_structured_prompt_is_used_and_versioned_with_runtime_contracts(self):
        state = {}
        with patch("poros_api.explorer_agent.request_llm_json", return_value={"tool": "finish", "message": "请说明方向"}) as model:
            run_agent(self.payload(), lambda **values: state.update(values), Event())
        self.assertEqual(model.call_args.args[0], SYSTEM)
        self.assertEqual(sum(line.startswith("# ") for line in SYSTEM.splitlines()), 7)
        context = json.loads(model.call_args.args[1])
        self.assertEqual(set(context["tools"]), {"search", "expand", "analyze", "select", "finish"})
        self.assertEqual(context["tools"]["analyze"]["max_repositories"], 2)
        self.assertIn("output_schema", context)
        self.assertEqual(state["agent_prompt_version"], PROMPT_VERSION)
        self.assertEqual(state["checkpoint"]["agent_prompt_version"], PROMPT_VERSION)

    def test_search_observation_then_analysis_then_answer(self):
        state = {}
        decisions = [
            {"tool": "search", "arguments": {"query": "coding agent memory"}},
            {"tool": "analyze", "arguments": {"repositories": ["sample/agent"], "query": "memory"}},
            {"tool": "finish", "message": "已整理材料", "arguments": {}},
        ]
        graph = {"repos": [{"id": "1", "name": "sample/agent"}], "edges": [], "warnings": []}
        atlas = {"understandings": [{"name": "sample/agent", "facts": [{"claim": "文档事实"}]}], "relations": [], "status": "complete"}
        with patch("poros_api.explorer_agent.request_llm_json", side_effect=decisions) as model, \
                patch("poros_api.explorer_agent.explorer.explore", return_value=graph), \
                patch("poros_api.explorer_agent.atlas_jobs.start", return_value={"id": "a"}), \
                patch("poros_api.explorer_agent.atlas_jobs.job", return_value={"status": "completed", "result": atlas}):
            run_agent(self.payload(), lambda **v: state.update(v), Event())
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["atlas"], atlas)
        self.assertIn("sample/agent", model.call_args_list[1].args[1])

    def test_feedback_can_change_query(self):
        decisions = [{"tool": "search", "arguments": {"query": q, "correction": {"kind": "empty", "reason": "No matches"}}} for q in ("too specific", "agent memory")]
        decisions.append({"tool": "finish", "message": "没有可靠结果"})
        with patch("poros_api.explorer_agent.request_llm_json", side_effect=decisions) as model, \
                patch("poros_api.explorer_agent.explorer.explore", return_value={"repos": [], "edges": []}) as search:
            run_agent(self.payload(), lambda **v: None, Event())
        self.assertEqual(search.call_count, 2)
        self.assertIn('"count": 0', model.call_args_list[1].args[1])

    def test_budget_is_enforced_not_only_prompted(self):
        state = {}
        with patch("poros_api.explorer_agent.request_llm_json", side_effect=[
            {"tool": "search", "arguments": {"query": f"agent route{i}", "correction": {"kind": "empty", "reason": "No matches"}}} for i in range(TOOL_LIMIT + 1)
        ]), \
                patch("poros_api.explorer_agent.explorer.explore", return_value={"repos": [], "edges": []}) as search:
            run_agent(self.payload(), lambda **v: state.update(v), Event())
        self.assertEqual(TOOL_LIMIT, 10)
        self.assertEqual(search.call_count, 2)
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["stop_reason"], "awaiting_user")
        self.assertLess(state["budget"]["used"], 10)
        self.assertEqual(len(state["checkpoint"]["search"]["history"]), 2)

    def test_analysis_cannot_target_invented_repositories(self):
        with patch("poros_api.explorer_agent.request_llm_json", side_effect=[
            {"tool": "analyze", "arguments": {"repositories": ["invented/repo"]}},
            {"tool": "finish", "message": "需要先搜索"},
        ]), patch("poros_api.explorer_agent.atlas_jobs.start") as analyze:
            run_agent(self.payload(), lambda **v: None, Event())
        analyze.assert_not_called()

    def test_cancel_prevents_model_and_tool_calls(self):
        cancel = Event()
        cancel.set()
        with patch("poros_api.explorer_agent.request_llm_json") as model:
            run_agent(self.payload(), lambda **v: None, cancel)
        model.assert_not_called()

    def test_upstream_failure_stops_without_paid_retry_loop(self):
        state = {}
        with patch("poros_api.explorer_agent.request_llm_json", return_value={"tool": "search", "arguments": {}}) as model, \
                patch("poros_api.explorer_agent.explorer.explore", side_effect=HTTPException(502, "secret upstream body")):
            run_agent(self.payload(), lambda **v: state.update(v), Event())
        self.assertEqual(model.call_count, 1)
        self.assertEqual(state["status"], "failed")
        self.assertNotIn("secret", state["error"])

    def test_model_echo_fields_are_not_executed(self):
        state = {}
        with patch("poros_api.explorer_agent.request_llm_json", return_value={
            "tool": "finish", "message": "请说明目标", "current": {}, "conversation": [],
        }):
            run_agent(self.payload(), lambda **v: state.update(v), Event())
        self.assertEqual(state["answer"], "请说明目标")

    def test_empty_followup_retains_project_and_can_analyze_it(self):
        state = {}
        first = {"repos": [{"id": "1", "name": "sample/agent"}], "edges": [], "warnings": []}
        with patch("poros_api.explorer_agent.request_llm_json", side_effect=[
            {"tool": "search"},
            {"tool": "search", "arguments": {"queries": [{"query": "coding feedback"}], "correction": {"kind": "off_topic", "reason": "Need coding feedback implementations"}}},
            {"tool": "analyze", "arguments": {"repositories": ["sample/agent"]}},
            {"tool": "finish", "message": "保留并整理已有项目"},
        ]) as model, patch("poros_api.explorer_agent.explorer.explore", side_effect=[first, {"repos": [], "edges": []}]), \
                patch("poros_api.explorer_agent.atlas_jobs.start", return_value={"id": "a"}) as analyze, \
                patch("poros_api.explorer_agent.atlas_jobs.job", return_value={"status": "completed", "result": {"status": "partial"}}):
            run_agent(self.payload(), lambda **v: state.update(v), Event())
        self.assertEqual([r["name"] for r in state["graph"]["repos"]], ["sample/agent"])
        self.assertEqual(state["search"]["queries"][-1]["returned"], 0)
        self.assertEqual(state["search"]["pool_count"], 1)
        self.assertIn('"returned": 0', model.call_args_list[2].args[1])
        self.planner.assert_called_once()
        analyze.assert_called_once()

    def test_read_only_followup_does_not_pay_for_search_plan(self):
        with patch("poros_api.explorer_agent.request_llm_json", return_value={"tool": "finish", "message": "已有材料"}):
            run_agent(self.payload(), lambda **v: None, Event())
        self.planner.assert_not_called()

    def test_selection_promotes_recalled_project_before_analysis(self):
        self.planner.return_value.candidate_limit = 1
        state = {}
        graph = {"repos": [{"id": "1", "name": "sample/noisy"}, {"id": "2", "name": "sample/relevant"}], "edges": []}
        with patch("poros_api.explorer_agent.request_llm_json", side_effect=[
            {"tool": "search"},
            {"tool": "analyze", "selection": ["sample/relevant"], "arguments": {"repositories": ["sample/relevant"]}},
            {"tool": "finish", "message": "待核实的候选"},
        ]) as model, patch("poros_api.explorer_agent.explorer.explore", return_value=graph), \
                patch("poros_api.explorer_agent.atlas_jobs.start", return_value={"id": "a"}) as analyze, \
                patch("poros_api.explorer_agent.atlas_jobs.job", return_value={"status": "completed", "result": {"status": "partial"}}):
            run_agent(self.payload(), lambda **v: state.update(v), Event())
        self.assertIn('"name": "sample/relevant"', model.call_args_list[1].args[1])
        self.assertEqual(state["graph"]["repos"][0]["name"], "sample/relevant")
        self.assertEqual(state["search"]["pool_count"], 2)
        analyze.assert_called_once()

    def test_empty_search_does_not_clear_previous_evidence(self):
        state = {}
        graph = {"repos": [{"id": "1", "name": "sample/agent"}], "edges": []}
        atlas = {"understandings": [{"name": "sample/agent", "facts": []}], "status": "partial"}
        with patch("poros_api.explorer_agent.request_llm_json", side_effect=[{"tool": "search"}, {"tool": "finish"}]), \
                patch("poros_api.explorer_agent.explorer.explore", return_value={"repos": [], "edges": []}):
            run_agent(self.payload(), lambda **v: state.update(v), Event(), {"graph": graph, "atlas": atlas})
        self.assertEqual(state["atlas"], atlas)

    def test_candidate_limit_is_not_deep_read_limit(self):
        self.planner.return_value.deep_read_limit = 1
        graph = {"repos": [{"id": str(i), "name": f"sample/agent{i}"} for i in range(3)], "edges": []}
        state = {}
        with patch("poros_api.explorer_agent.request_llm_json", side_effect=[
            {"tool": "search"},
            {"tool": "analyze", "arguments": {"repositories": [r["name"] for r in graph["repos"]]}},
            {"tool": "analyze", "arguments": {"repositories": ["sample/agent2"]}},
            {"tool": "finish"},
        ]), patch("poros_api.explorer_agent.explorer.explore", return_value=graph), \
                patch("poros_api.explorer_agent.atlas_jobs.start", return_value={"id": "a"}) as analyze, \
                patch("poros_api.explorer_agent.atlas_jobs.job", return_value={"status": "completed", "result": {"status": "partial"}}):
            run_agent(self.payload(), lambda **v: state.update(v), Event())
        self.assertEqual(len(analyze.call_args.args[0].repositories), 1)
        self.assertEqual(analyze.call_args.args[0].repositories, ["sample/agent2"])
        analyze.assert_called_once()
        self.assertEqual(len(state["graph"]["repos"]), 3)

    def test_ui_stars_override_recognized_filter_and_cannot_be_relaxed(self):
        self.planner.return_value.hard_filters = SearchFilters(min_stars=100)
        payload = self.payload().model_copy(update={"filters": SearchFilters(min_stars=5000)})
        with patch("poros_api.explorer_agent.request_llm_json", side_effect=[
            {"tool": "search"},
            {"tool": "search", "arguments": {"queries": [{"query": "agent memory", "filters": {"min_stars": 0}}], "correction": {"kind": "empty", "reason": "No matches"}}},
            {"tool": "finish"},
        ]), patch("poros_api.explorer_agent.explorer.explore", return_value={"repos": [], "edges": []}) as search:
            run_agent(payload, lambda **v: None, Event())
        self.assertEqual([call.args[0].filters.min_stars for call in search.call_args_list], [5000, 5000])

    def test_resume_retains_hidden_candidates_and_skips_completed_query(self):
        self.planner.return_value.candidate_limit = 1
        first = {}
        graph = {"repos": [{"id": "1", "name": "sample/visible"}, {"id": "2", "name": "sample/hidden"}], "edges": []}
        with patch("poros_api.explorer_agent.TOOL_LIMIT", 1), \
                patch("poros_api.explorer_agent.request_llm_json", return_value={"tool": "search"}), \
                patch("poros_api.explorer_agent.explorer.explore", return_value=graph):
            run_agent(self.payload(), lambda **v: first.update(v), Event())
        self.assertEqual(first["status"], "paused")
        self.planner.reset_mock()
        state = {}
        with patch("poros_api.explorer_agent.request_llm_json", side_effect=[
            {"tool": "search", "arguments": {"queries": [{"query": "coding agent memory"}], "correction": {"kind": "off_topic", "reason": "Need coding memory rather than generic agents"}}},
            {"tool": "finish", "selection": ["sample/hidden"], "message": "沿用已有候选"},
        ]) as model, patch("poros_api.explorer_agent.explorer.explore") as search:
            run_agent(self.payload().model_copy(update={"resume": True}), lambda **v: state.update(v), Event(), first)
        self.planner.assert_not_called()
        search.assert_not_called()
        self.assertIn("sample/hidden", model.call_args_list[0].args[1])
        self.assertEqual(state["graph"]["repos"][0]["name"], "sample/hidden")
        self.assertEqual(state["search"]["pool_count"], 2)
        self.assertEqual(len(first["checkpoint"]["search"]["history"]), 1)

    def test_resume_keeps_existing_analysis_and_does_not_offer_reread(self):
        atlas = {"status": "partial", "understandings": [{"name": "sample/agent", "facts": []}]}
        previous = {"graph": {"repos": [{"id": "1", "name": "sample/agent"}], "edges": []}, "atlas": atlas,
                    "checkpoint": {"version": 1, "tool_history": [{"tool": "analyze", "ok": True}],
                                   "analyzed": True, "search": None}}
        state = {}
        with patch("poros_api.explorer_agent.request_llm_json", return_value={"tool": "finish", "message": "已有材料"}) as model:
            run_agent(self.payload().model_copy(update={"resume": True}), lambda **v: state.update(v), Event(), previous)
        import json
        self.assertNotIn("analyze", json.loads(model.call_args.args[1])["tools"])
        self.assertEqual(state["atlas"], atlas)

    def test_unavailable_analysis_is_not_misreported_as_budget_exhausted(self):
        state = {}
        self.planner.return_value.deep_read_limit = 0
        with patch("poros_api.explorer_agent.request_llm_json", side_effect=[
            {"tool": "search"}, {"tool": "analyze", "arguments": {"repositories": ["sample/agent"]}},
            {"tool": "finish", "message": "只返回检索结果"},
        ]), patch("poros_api.explorer_agent.explorer.explore", return_value={"repos": [], "edges": []}), \
                patch("poros_api.explorer_agent.atlas_jobs.start") as analyze:
            run_agent(self.payload(), lambda **v: state.update(v), Event())
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["answer"], "只返回检索结果")
        analyze.assert_not_called()

    def test_final_answer_provider_failure_still_allows_continuation(self):
        state = {}
        with patch("poros_api.explorer_agent.TOOL_LIMIT", 1), \
                patch("poros_api.explorer_agent.request_llm_json", side_effect=[{"tool": "search"}, LLMProviderError("private body")]), \
                patch("poros_api.explorer_agent.explorer.explore", return_value={"repos": [], "edges": []}):
            run_agent(self.payload(), lambda **v: state.update(v), Event())
        self.assertEqual(state["status"], "paused")
        self.assertIn("checkpoint", state)
        self.assertNotIn("private", state["answer"])
