import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from threading import Event
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from poros_api import agent_jobs
from poros_api.explorer_agent import AgentRequest
from poros_api.explorer_session_store import ExplorerSessionStore


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = ExplorerSessionStore(Path(temp.name) / "sessions.sqlite")
        session = self.store.create()
        storage = patch("poros_api.agent_jobs.get_session_store", return_value=self.store)
        storage.start()
        self.addCleanup(storage.stop)
        self.record = {"id": "paused", "session_id": session["id"], "status": "paused", "events": [],
                       "graph": {"repos": [{"name": "sample/repo"}], "edges": []}, "atlas": {"status": "partial"},
                       "checkpoint": {"version": 1, "search": None, "tool_history": [], "analyzed": True,
                                      "filters": {"min_stars": 1000}, "messages": [{"role": "user", "content": "原始详细需求"}]}}
        self.store.begin(self.record, {"role": "user", "content": "原始详细需求"})
        self.store.save_run(self.record)
        jobs = patch.dict(agent_jobs._jobs, {"paused": {**self.record, "active": False, "cancel": Event()}}, clear=True)
        jobs.start()
        self.addCleanup(jobs.stop)
        provider = patch("poros_api.agent_jobs.llm_available", return_value=True)
        provider.start()
        self.addCleanup(provider.stop)

    def request(self, previous="paused"):
        return AgentRequest(messages=[{"role": "user", "content": "继续"}], resume=True,
                            previous_run_id=previous, filters={"min_stars": 0})

    def test_resume_uses_server_context_filters_and_blocks_duplicate(self):
        with patch.object(agent_jobs._executor, "submit") as submit:
            result = agent_jobs.start(self.request())
        _, _, payload, previous = submit.call_args.args
        self.assertEqual(payload.messages[0].content, "原始详细需求")
        self.assertEqual(payload.filters.min_stars, 1000)
        self.assertEqual(previous["atlas"], self.record["atlas"])
        self.assertEqual(self.store.run("paused")["resumed_by"], result["id"])
        agent_jobs._jobs[result["id"]]["active"] = False
        with self.assertRaises(HTTPException) as error:
            agent_jobs.start(self.request())
        self.assertEqual(error.exception.status_code, 409)

    def test_expired_resume_does_not_start_fresh_search(self):
        with patch.object(agent_jobs._executor, "submit") as submit, self.assertRaises(HTTPException) as error:
            agent_jobs.start(self.request("missing"))
        self.assertEqual(error.exception.status_code, 410)
        submit.assert_not_called()

    def test_only_paused_tasks_are_resumable(self):
        self.record["status"] = "completed"
        self.store.save_run(self.record)
        with self.assertRaises(HTTPException) as error:
            agent_jobs.start(self.request())
        self.assertEqual(error.exception.status_code, 409)

    def test_public_status_does_not_expose_internal_checkpoint(self):
        response = agent_jobs.get("paused")
        self.assertTrue(response["can_continue"])
        self.assertNotIn("checkpoint", response)
        self.assertNotIn("cancel", response)
        self.record["resumed_by"] = "new"
        self.store.save_run(self.record)
        self.assertFalse(agent_jobs.get("paused")["can_continue"])

    def test_concurrent_work_still_blocks_resume(self):
        agent_jobs._jobs["active"] = {"active": True}
        with self.assertRaises(HTTPException) as error:
            agent_jobs.start(self.request())
        self.assertEqual(error.exception.status_code, 429)

    def test_http_resume_contract_restores_materials_without_exposing_checkpoint(self):
        app = FastAPI()
        app.include_router(agent_jobs.router)
        def finish(payload, publish, cancel, previous):
            self.assertTrue(payload.resume)
            self.assertEqual(payload.filters.min_stars, 1000)
            publish(status="completed", graph=previous["graph"], atlas=previous["atlas"], answer="已复用材料")
        with TestClient(app) as client, patch("poros_api.agent_jobs.run_agent", side_effect=finish), \
                patch.object(agent_jobs._executor, "submit", side_effect=lambda fn, *args: fn(*args)):
            paused = client.get("/api/explore/agent/runs/paused").json()
            self.assertTrue(paused["can_continue"])
            response = client.post("/api/explore/agent/runs", json=self.request().model_dump())
            self.assertEqual(response.status_code, 200)
            done = client.get("/api/explore/agent/runs/" + response.json()["id"]).json()
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["atlas"], self.record["atlas"])
        self.assertFalse(done["can_continue"])
        self.assertNotIn("checkpoint", done)
