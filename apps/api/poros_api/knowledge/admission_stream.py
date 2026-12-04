"""Progress transport for direct discovery; business policy stays in GraphAdmission."""

import asyncio
import json
from queue import Queue, Empty, Full
from threading import Event, Thread

from fastapi.responses import StreamingResponse

from poros_api.knowledge.graph_admission import GraphAdmission
from poros_api.infra.llm_resilience import call_context


def stream_admission(acquire, previous=None):
    cancel, messages = Event(), Queue(maxsize=32)

    def send(value):
        if cancel.is_set():
            return
        try:
            messages.put_nowait(value)
        except Full:
            try:
                messages.get_nowait()
            except Empty:
                pass
            messages.put_nowait(value)

    def work():
        try:
            with call_context(cancel=cancel):
                raw = acquire()
                send({"kind": "progress", "message": f"找到 {len(raw.get('repos', []))} 个候选，开始 README 基础分析",
                      "result": {**raw, "repos": [], "edges": [], "candidates": raw.get("repos", []), "candidate_edges": raw.get("edges", []),
                                 "admission": {"version": 1, "accepted": 0, "total": len(raw.get("repos", [])), "states": []}}})
                result = GraphAdmission().project(raw, previous=previous, cancel=cancel,
                    progress=lambda graph, message: send({"kind": "progress", "result": graph, "message": message}))
                send({"kind": "result", "result": result})
        except Exception:
            send({"kind": "error", "message": "检索或基础分析未完成，已取得的材料可复用，请重试。"})

    async def events():
        Thread(target=work, daemon=True, name="poros-admission").start()
        try:
            while not cancel.is_set():
                try:
                    value = await asyncio.to_thread(messages.get, True, 1)
                except Empty:
                    yield '\n'
                    continue
                yield json.dumps(value, ensure_ascii=False) + "\n"
                if value["kind"] in {"result", "error"}:
                    return
        finally:
            cancel.set()

    return StreamingResponse(events(), media_type="application/x-ndjson", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
