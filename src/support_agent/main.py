"""Synchronous FastAPI application factory with formal auth, isolated channels, and React SPA."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg_pool import ConnectionPool
from sqlalchemy.orm import Session, sessionmaker

from support_agent.agent.graph import SupportOrchestrator, to_psycopg_conninfo
from support_agent.agent.llm import create_default_llm
from support_agent.api.auth import auth_router
from support_agent.api.dev import dev_router
from support_agent.api.operator import router as operator_router
from support_agent.api.operator import system_router
from support_agent.api.user import router as user_router
from support_agent.config import get_settings
from support_agent.db.session import get_db
from support_agent.tools.escalation import escalate_to_human

STATIC_DIST_DIR = Path(__file__).resolve().parent / "static_dist"
LEGACY_STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(
    *,
    llm: Any | None = None,
    checkpointer: Any | None = None,
    session_factory: sessionmaker[Session] | None = None,
    enable_dev_seed: bool | None = None,
) -> FastAPI:
    """Create the synchronous FastAPI application instance."""
    settings = get_settings()
    dev_seed_enabled = settings.enable_dev_seed if enable_dev_seed is None else enable_dev_seed

    app = FastAPI(title="Action-Closing Customer Support & Ticket Agent", version="0.2.0")

    if session_factory is not None:

        def _override_db() -> Generator[Session, None, None]:
            db = session_factory()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = _override_db

    pool: ConnectionPool[Any] | None = None
    active_checkpointer = checkpointer
    if active_checkpointer is None:
        conninfo = to_psycopg_conninfo(settings.database_url)
        pool = ConnectionPool(
            conninfo=conninfo,
            min_size=1,
            max_size=6,
            kwargs={"autocommit": True, "prepare_threshold": 0},
        )
        saver = PostgresSaver(pool)
        saver.setup()
        active_checkpointer = saver
        app.state.pg_pool = pool

    app.state.orchestrator = SupportOrchestrator(
        llm=llm or create_default_llm(),
        checkpointer=active_checkpointer,
        extra_tools=(escalate_to_human,),
    )

    app.include_router(auth_router)
    app.include_router(user_router)
    app.include_router(operator_router)
    app.include_router(system_router)
    if dev_seed_enabled:
        app.include_router(dev_router)

    if (STATIC_DIST_DIR / "index.html").exists():
        assets_dir = STATIC_DIST_DIR / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/", include_in_schema=False)
        @app.get("/admin", include_in_schema=False)
        @app.get("/admin/{full_path:path}", include_in_schema=False)
        @app.get("/chat", include_in_schema=False)
        @app.get("/chat/{full_path:path}", include_in_schema=False)
        def serve_spa(full_path: str = "") -> FileResponse:
            _ = full_path
            return FileResponse(STATIC_DIST_DIR / "index.html")
    elif LEGACY_STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(LEGACY_STATIC_DIR)), name="static")

        @app.get("/", include_in_schema=False)
        def serve_legacy_index() -> FileResponse:
            return FileResponse(LEGACY_STATIC_DIR / "index.html")

    return app
