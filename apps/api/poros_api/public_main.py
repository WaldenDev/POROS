"""Explorer-only application; durable exploration sessions, no legacy workbench routes."""

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from poros_api.knowledge.atlas_jobs import router as atlas_router
from poros_api.exploration.explorer import router as explorer_router
from poros_api.infra.llm import llm_available
from poros_api.exploration.agent_jobs import router as agent_router
from poros_api.sessions.explorer_sessions import router as sessions_router
from poros_api.sessions.explorer_session_store import get_session_store
from poros_api.knowledge.atlas_store import AtlasStore
from poros_api.knowledge.project_dossiers import router as dossiers_router


@asynccontextmanager
async def lifespan(app):
    AtlasStore()
    get_session_store().recover_interrupted()
    yield


app = FastAPI(title="POROS Explorer", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[f"http://{host}:{port}" for host in ("127.0.0.1", "localhost") for port in (5177, 5178)],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)
app.include_router(explorer_router)
app.include_router(atlas_router)
app.include_router(agent_router)
app.include_router(sessions_router)
app.include_router(dossiers_router)


@app.get("/api/health")
def health():
    return {"status": "ok", "product": "explorer", "model_configured": llm_available()}
