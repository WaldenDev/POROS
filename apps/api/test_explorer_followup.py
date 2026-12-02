import json
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from poros_api import agent_jobs, explorer_agent
from poros_api.explorer_agent import AgentRequest
from poros_api.explorer_candidates import CandidatePool, followup_candidates
from poros_api.explorer_search import EnhancedSearch
from poros_api.explorer_search_intent import SearchIntent
from poros_api.explorer_session_store import ExplorerSessionStore


def graph(*names):
    return {"query": "agent memory", "repos": [
        {"id": name, "name": name, "stars": 1000, "description": name, "topics": ["memory"]}
        for name in names], "edges": [], "warnings": []}


class FollowupTests(unittest.TestCase):
    def setUp(self):
        gate = patch("poros_api.explorer_agent.GraphAdmission.project", side_effect=lambda graph, **_: graph)
        gate.start()
        self.addCleanup(gate.stop)

    def seed(self):
        search = EnhancedSearch(SearchIntent(objective="coding agents", candidate_limit=2, deep_read_limit=0,
                                            queries=[{"query": "agent memory"}]))
        with patch.object(explorer_agent.explorer, "explore", return_value=graph("demo/a", "demo/b", "demo/hidden")):
            search.run(search.intent.queries, Event(), lambda *args: None)
        search.pool.select(["demo/a", "demo/b"])
        return {"graph": search.pool.graph, "atlas": None,
                "checkpoint": {"version": 1, "search": search.checkpoint(), "analyzed": True,
                               "tool_history": [{"tool": "search", "ok": True}],
                               "turn": {"acquisitions": 2, "rejections": 0}}}

    def previous(self, head):
        return {"graph": deepcopy(head["graph"]), "atlas": head["atlas"],
                "candidate_state": followup_candidates(head["graph"], head)}

    def payload(self, **values):
        return AgentRequest(messages=[{"role": "user", "content": "从已有候选里留两个适合个人的项目"}], **values)

    def test_followup_selects_hidden_candidates_without_search_or_intent_call(self):
        head = self.seed()
        state = {}
        with patch.object(explorer_agent, "request_llm_json", return_value={
            "tool": "finish", "selection": ["demo/hidden", "demo/a"], "message": "已裁剪"}) as model, \
                patch.object(explorer_agent, "recognize_search_intent", side_effect=AssertionError("Unneeded intent call")), \
                patch.object(explorer_agent.explorer, "explore", side_effect=AssertionError("Unneeded search")):
            explorer_agent.run_agent(self.payload(), lambda **v: state.update(v), Event(), self.previous(head))
        context = json.loads(model.call_args.args[1])
        self.assertEqual(len(context["recalled_candidates"]), 3)
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["budget"]["used"], 0)
        self.assertEqual([r["name"] for r in state["graph"]["repos"]], ["demo/hidden", "demo/a"])
        self.assertIsNone(state["checkpoint"]["search"])
        pool = CandidatePool()
        pool.restore(state["checkpoint"]["candidate_pool"], state["graph"])
        self.assertEqual(len(pool.names), 3)

    def test_explicit_select_tool_is_available_without_a_search_object(self):
        state = {}
        with patch.object(explorer_agent, "request_llm_json", side_effect=[
            {"tool": "select", "arguments": {"repositories": ["demo/hidden"]}},
            {"tool": "finish", "message": "已选好"},
        ]), patch.object(explorer_agent.explorer, "explore") as search:
            explorer_agent.run_agent(self.payload(), lambda **v: state.update(v), Event(), self.previous(self.seed()))
        search.assert_not_called()
        self.assertEqual(state["graph"]["repos"][0]["name"], "demo/hidden")
        self.assertEqual(state["checkpoint"]["tool_history"][0]["tool"], "select")
        self.assertEqual(state["budget"]["used"], 1)

    def test_legacy_map_without_checkpoint_can_be_selected(self):
        state = {}
        with patch.object(explorer_agent, "request_llm_json", return_value={"tool": "finish", "selection": ["demo/b"]}), \
                patch.object(explorer_agent.explorer, "explore") as search:
            explorer_agent.run_agent(self.payload(), lambda **v: state.update(v), Event(), {"graph": graph("demo/a", "demo/b")})
        search.assert_not_called()
        self.assertEqual([r["name"] for r in state["graph"]["repos"]], ["demo/b"])

    def test_frontend_multiselection_keeps_pool_instead_of_discarding_map(self):
        head = self.seed()
        state = {}
        with patch.object(explorer_agent, "request_llm_json", return_value={"tool": "finish", "selection": ["demo/a"]}) as model:
            explorer_agent.run_agent(self.payload(repositories=["demo/a"]), lambda **v: state.update(v), Event(), self.previous(head))
        context = json.loads(model.call_args.args[1])
        self.assertEqual(context["candidate_context"]["focus_repositories"], ["demo/a"])
        self.assertEqual(len(context["recalled_candidates"]), 3)
        self.assertEqual(state["status"], "completed")

    def test_new_ui_filters_restrict_selection_without_destroying_raw_pool(self):
        head = self.seed()
        previous = self.previous(head)
        state = {}
        with patch.object(explorer_agent, "request_llm_json", return_value={"tool": "finish"}) as model:
            explorer_agent.run_agent(self.payload(filters={"min_stars": 5000}), lambda **v: state.update(v), Event(), previous)
        context = json.loads(model.call_args.args[1])
        self.assertEqual(context["recalled_candidates"], [])
        self.assertEqual(context["current"]["projects"], [])
        self.assertEqual(state["graph"]["repos"], [])
        reopened = {"graph": state["graph"], "candidate_state": state["checkpoint"]["candidate_pool"]}
        with patch.object(explorer_agent, "request_llm_json", return_value={"tool": "finish", "selection": ["demo/hidden"]}):
            explorer_agent.run_agent(self.payload(filters={"min_stars": 0}), lambda **v: state.update(v), Event(), reopened)
        self.assertEqual(state["graph"]["repos"][0]["name"], "demo/hidden")

    def test_missing_capability_can_trigger_new_search_and_preserve_pool(self):
        head = self.seed()
        new_intent = SearchIntent(objective="local coding agents", candidate_limit=4, queries=[{"query": "offline agent"}])
        state = {}
        with patch.object(explorer_agent, "request_llm_json", side_effect=[
            {"tool": "search", "message": "已有候选缺少本地运行信息，补充本地方案"},
            {"tool": "finish", "selection": ["demo/hidden", "demo/local"]},
        ]), patch.object(explorer_agent, "recognize_search_intent", return_value=new_intent) as planner, \
                patch.object(explorer_agent.explorer, "explore", return_value=graph("demo/local")) as search:
            explorer_agent.run_agent(self.payload(), lambda **v: state.update(v), Event(), self.previous(head))
        planner.assert_called_once()
        search.assert_called_once()
        self.assertEqual(state["search"]["pool_count"], 4)
        self.assertEqual([r["name"] for r in state["graph"]["repos"]], ["demo/hidden", "demo/local"])

    def test_prior_queries_are_not_reissued_on_followup(self):
        head = self.seed()
        old_intent = SearchIntent.model_validate(head["checkpoint"]["search"]["intent"])
        state = {}
        with patch.object(explorer_agent, "request_llm_json", side_effect=[{"tool": "search"}, {"tool": "finish"}]), \
                patch.object(explorer_agent, "recognize_search_intent", return_value=old_intent), \
                patch.object(explorer_agent.explorer, "explore") as search:
            explorer_agent.run_agent(self.payload(), lambda **v: state.update(v), Event(), self.previous(head))
        search.assert_not_called()
        self.assertEqual(state["search"]["queries"][0]["skipped"], "already_searched")
        self.assertEqual(state["search"]["pool_count"], 3)

    def test_new_subject_replaces_pool_only_after_nonempty_result(self):
        head = self.seed()
        intent = SearchIntent(objective="reverse engineering", scope="replace", queries=[{"query": "reverse tools"}])
        for result in (graph(), graph("reverse/tool")):
            state = {}
            with self.subTest(result=result), patch.object(explorer_agent, "request_llm_json", side_effect=[{"tool": "search"}, {"tool": "finish"}]), \
                    patch.object(explorer_agent, "recognize_search_intent", return_value=intent), \
                    patch.object(explorer_agent.explorer, "explore", return_value=result):
                explorer_agent.run_agent(self.payload(), lambda **v: state.update(v), Event(), self.previous(head))
            expected = ["reverse/tool"] if result["repos"] else ["demo/a", "demo/b"]
            self.assertEqual([r["name"] for r in state["graph"]["repos"]], expected)
            self.assertEqual(state["search"]["pool_count"], 1 if result["repos"] else 3)

    def test_changed_manual_map_does_not_recover_unrelated_hidden_candidates(self):
        head = self.seed()
        self.assertIsNone(followup_candidates(graph("new/direction"), head))
        changed = deepcopy(head["graph"])
        changed["query"] = "different subject"
        self.assertIsNone(followup_candidates(changed, head))

    def test_new_turn_can_analyze_without_inheriting_previous_deep_read_ban(self):
        head = self.seed()
        state = {}
        cancel = Event()
        with patch.object(explorer_agent, "request_llm_json", side_effect=[
            {"tool": "analyze", "arguments": {"repositories": ["demo/a"], "query": "memory design"}},
            {"tool": "finish"},
        ]), patch.object(explorer_agent.atlas_jobs, "start", return_value={"id": "reading"}) as analyze, \
                patch.object(explorer_agent.atlas_jobs, "job", return_value={"status": "completed", "result": {"understandings": [{"name": "sample/agent", "facts": [{"claim": "文档事实"}]}]}}), \
                patch.object(cancel, "wait", return_value=False), patch.object(explorer_agent.explorer, "explore") as search:
            explorer_agent.run_agent(self.payload(), lambda **v: state.update(v), cancel, self.previous(head))
        analyze.assert_called_once()
        search.assert_not_called()
        self.assertEqual(state["status"], "completed")

    def test_invalid_selection_never_invokes_search_implicitly(self):
        head = self.seed()
        state = {}
        with patch.object(explorer_agent, "request_llm_json", side_effect=[
            {"tool": "select", "arguments": {"repositories": ["fake/repo"]}},
            {"tool": "finish", "selection": ["demo/a"]},
        ]), patch.object(explorer_agent.explorer, "explore") as search:
            explorer_agent.run_agent(self.payload(), lambda **v: state.update(v), Event(), self.previous(head))
        search.assert_not_called()
        self.assertEqual(state["status"], "completed")
        self.assertFalse(state["checkpoint"]["tool_history"][0]["ok"])

    def test_session_head_pool_survives_restart_and_multiple_nonsearch_turns(self):
        head = self.seed()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "sessions.db"
            store = ExplorerSessionStore(path)
            session = store.create()
            record = {**head, "id": "initial", "session_id": session["id"], "status": "completed",
                      "events": [], "answer": "initial", "error": ""}
            store.begin(record, {"role": "user", "content": "initial"})
            store.save_run(record)
            for target in ("demo/hidden", "demo/b"):
                store = ExplorerSessionStore(path)
                with patch.object(agent_jobs, "get_session_store", return_value=store), \
                        patch.object(agent_jobs, "llm_available", return_value=True), \
                        patch.dict(agent_jobs._jobs, {}, clear=True), \
                        patch.object(agent_jobs._executor, "submit") as submit, \
                        patch.object(explorer_agent, "request_llm_json", return_value={"tool": "finish", "selection": [target]}) as model, \
                        patch.object(explorer_agent.explorer, "explore", side_effect=AssertionError("Search not needed")):
                    started = agent_jobs.start(self.payload(session_id=session["id"], previous_run_id="initial"))
                    worker, *args = submit.call_args.args
                    worker(*args)
                self.assertEqual(store.get(session["id"])["view"]["graph"]["repos"][0]["name"], target)
                self.assertEqual(len(json.loads(model.call_args.args[1])["recalled_candidates"]), 3)
                self.assertIsNotNone(store.run(started["id"])["checkpoint"]["candidate_pool"])


if __name__ == "__main__":
    unittest.main()
