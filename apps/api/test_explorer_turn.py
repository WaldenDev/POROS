import json
import unittest
from threading import Event
from unittest.mock import patch

from poros_api.explorer_agent import AgentRequest, run_agent
from poros_api.explorer_search_intent import SearchIntent
from poros_api.explorer_turn import ActionContractError, ExplorationTurn, prepare_analysis
from poros_api.llm import LLMProviderError


NAMES = ["sample/one", "sample/two", "sample/three"]
GRAPH = {"repos": [{"id": name, "name": name, "stars": 1000} for name in NAMES], "edges": []}


class TurnTests(unittest.TestCase):
    def setUp(self):
        gate = patch("poros_api.explorer_agent.GraphAdmission.project", side_effect=lambda graph, **_: graph)
        gate.start()
        self.addCleanup(gate.stop)

    def test_policy_closes_acquisition_after_two_batches_and_analysis_after_delivery(self):
        tools = {name: {} for name in ("search", "expand", "analyze", "finish")}
        turn = ExplorationTurn(acquisitions=2)
        self.assertEqual(set(turn.available(tools, False, 2)), {"analyze", "finish"})
        self.assertEqual(set(turn.available(tools, True, 2)), {"finish"})
        self.assertEqual(set(turn.available(tools, False, 0)), {"finish"})
        self.assertEqual(ExplorationTurn.restore(turn.snapshot(), []).acquisitions, 2)
        self.assertEqual(ExplorationTurn.restore(None, [{"tool": "search"}] * 6).acquisitions, 6)

    def test_correction_requires_observed_gap_and_rejects_false_empty(self):
        turn = ExplorationTurn(acquisitions=1)
        for args in ({}, {"correction": "more"}, {"correction": {"kind": "more", "reason": "Could find better ones"}},
                     {"correction": {"kind": "empty", "reason": "No results"}}):
            with self.assertRaises(ActionContractError):
                turn.validate_correction(args, True)
        turn.validate_correction({"correction": {"kind": "off_topic", "reason": "Only tutorials, no executable agents"}}, True)
        turn.validate_correction({"correction": {"kind": "empty", "reason": "No matches"}}, False)

    def test_targets_rejected_not_truncated_and_case_deduplicated(self):
        with self.assertRaisesRegex(ActionContractError, "at most 2"):
            prepare_analysis({"repositories": NAMES}, NAMES, NAMES, 2)
        result = prepare_analysis({"repositories": ["SAMPLE/TWO", "sample/two"]}, NAMES, NAMES, 2)
        self.assertEqual(result.repositories, ["sample/two"])
        with self.assertRaises(ActionContractError):
            prepare_analysis({"repositories": ["sample/other"]}, NAMES, NAMES, 2)

    def test_focus_cannot_name_other_known_targets(self):
        with self.assertRaisesRegex(ActionContractError, "outside repositories"):
            prepare_analysis({"repositories": NAMES[:2], "query": "Inspect sample/three memory"}, NAMES, NAMES, 2)

    def execute(self, decisions, limit=2, failure=None):
        state, events = {}, []
        def publish(**values):
            state.update(values)
            if values.get("event"):
                events.append(values["event"])
        with patch("poros_api.explorer_agent.request_llm_json", side_effect=decisions) as model, \
                patch("poros_api.explorer_agent.recognize_search_intent", return_value=SearchIntent(
                    objective="coding memory", deep_read_limit=limit, queries=[{"query": "coding memory"}])), \
                patch("poros_api.explorer_agent.explorer.explore", return_value=GRAPH) as search, \
                patch("poros_api.explorer_agent.atlas_jobs.start", return_value={"id": "analysis"}) as analyze, \
                patch("poros_api.explorer_agent.atlas_jobs.job", return_value=failure or {
                    "status": "completed", "result": {"status": "partial", "understandings": [
                        {"name": name, "facts": [{"claim": "文档中记录的机制", "citation": {"url": "https://github.com/sample/one"}}]} for name in NAMES[:2]]}}):
            run_agent(AgentRequest(messages=[{"role": "user", "content": "找几个编码助手，深读两个"}]), publish, Event())
        return state, events, model, search, analyze

    def test_display_and_execution_use_validated_targets_not_model_message(self):
        state, events, _, _, analyze = self.execute([
            {"tool": "search"},
            {"tool": "analyze", "message": "正在深读 sample/three", "arguments": {"repositories": NAMES[:2], "query": "memory"}},
            {"tool": "finish", "message": "已交付"},
        ])
        self.assertNotIn("正在深读 sample/three", events)
        self.assertIn("正在深读：sample/one、sample/two", events)
        self.assertEqual(state["analysis_request"]["repositories"], NAMES[:2])
        self.assertEqual(analyze.call_args.args[0].repositories, NAMES[:2])
        self.assertEqual(state["checkpoint"]["tool_history"][-1]["arguments"]["repositories"], NAMES[:2])

    def test_oversized_or_conflicting_target_list_never_starts_analysis(self):
        for arguments in ({"repositories": NAMES}, {"repositories": NAMES[:2], "query": "Read sample/three"}):
            state, events, _, _, analyze = self.execute([
                {"tool": "search"}, {"tool": "analyze", "arguments": arguments},
                {"tool": "finish", "message": "请指定目标"},
            ])
            analyze.assert_not_called()
            self.assertFalse(any(e.startswith("正在深读：") for e in events))
            self.assertEqual({r["name"] for r in state["graph"]["repos"]}, set(NAMES))

    def test_completed_analysis_forces_delivery_and_does_not_expand_again(self):
        state, _, model, search, analyze = self.execute([
            {"tool": "search"}, {"tool": "analyze", "arguments": {"repositories": NAMES[:2]}},
            {"tool": "search", "arguments": {"query": "more agents"}},
        ])
        self.assertEqual(set(json.loads(model.call_args.args[1])["tools"]), {"finish"})
        search.assert_called_once()
        analyze.assert_called_once()
        self.assertEqual(state["stop_reason"], "partial_delivery")
        self.assertNotIn("预算", state["answer"])

    def test_failed_analysis_hands_back_without_more_search(self):
        state, _, _, search, _ = self.execute([
            {"tool": "search"}, {"tool": "analyze", "arguments": {"repositories": NAMES[:2]}},
            {"tool": "search"},
        ], failure={"status": "failed"})
        self.assertEqual(state["stop_reason"], "analysis_failed")
        self.assertIn("无需重新选择", state["answer"])
        search.assert_called_once()

    def test_summary_failure_preserves_results_and_returns_control(self):
        state, _, _, _, _ = self.execute([
            {"tool": "search"}, {"tool": "analyze", "arguments": {"repositories": NAMES[:2]}},
            LLMProviderError("private upstream body"),
        ])
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["stop_reason"], "partial_delivery")
        self.assertNotIn("private", state["answer"])

    def test_finish_cannot_hide_already_analyzed_targets(self):
        state, _, _, _, _ = self.execute([
            {"tool": "search"}, {"tool": "analyze", "arguments": {"repositories": NAMES[:2]}},
            {"tool": "finish", "selection": [NAMES[2]], "message": "Only a different project"},
        ])
        self.assertEqual(len(state["atlas"]["understandings"]), 2)
        self.assertIn(NAMES[0], [r["name"] for r in state["graph"]["repos"]])

    def test_zero_facts_reports_failure_without_summary_call_or_reselection(self):
        state, _, model, search, _ = self.execute([
            {"tool": "search"}, {"tool": "analyze", "arguments": {"repositories": NAMES[:2], "query": "memory"}},
        ], failure={"status": "completed", "result": {"understandings": [], "metrics": {
            "validation_errors": [{"type": "too_long"}]}}})
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["stop_reason"], "analysis_failed")
        self.assertEqual(model.call_count, 2)
        self.assertIn("结构校验错误", state["answer"])
        self.assertIn(NAMES[0], state["answer"])
        self.assertIn(NAMES[1], state["answer"])
        self.assertNotIn("你可以指定", state["answer"])
        search.assert_called_once()

    def test_invalid_final_response_keeps_cited_facts_and_records_reason(self):
        state, _, _, _, _ = self.execute([
            {"tool": "search"}, {"tool": "analyze", "arguments": {"repositories": NAMES[:2]}},
            {"tool": "not-a-tool"},
        ])
        self.assertEqual(state["delivery_reason"], "invalid_summary_format")
        self.assertIn("文档中记录的机制", state["answer"])
        self.assertIn("https://github.com/sample/one", state["answer"])
        self.assertEqual(state["stop_reason"], "partial_delivery")
