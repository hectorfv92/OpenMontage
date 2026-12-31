"""Servidor FastAPI de OpenMontage API para la app móvil."""

from __future__ import annotations

import asyncio
import json
import time

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from mobile_api import __version__, projects, tools_bridge
from mobile_api.agent import StageError
from mobile_api.auth import require_auth
from mobile_api.config import Settings, get_settings
from mobile_api.events import EventBus
from mobile_api.jobs import JobManager

SSE_HEARTBEAT_SECONDS = 15
MAX_UPLOAD_BYTES = 500 * 1024 * 1024


class ProjectCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    pipeline: str = Field(min_length=1, max_length=80)
    style_playbook: str | None = None
    series: str | None = None
    notes: str | None = None
    platform: str | None = None
    duration_seconds: int | None = Field(default=None, ge=1, le=3600)
    reference_url: str | None = None


class ApproveRequest(BaseModel):
    note: str | None = Field(default=None, max_length=4000)


class MessageRequest(BaseModel):
    text: str = Field(min_length=1, max_length=8000)


def _sse(payload: dict, event_id: int | None = None) -> str:
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _parse_last_event_id(request: Request) -> int | None:
    raw = request.headers.get("last-event-id") or request.query_params.get("last_event_id")
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(title="OpenMontage API", version=__version__, docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.bus = EventBus()
    app.state.jobs = JobManager(app.state.bus, settings)

    auth = [Depends(require_auth)]

    @app.exception_handler(projects.ProjectError)
    async def _project_error(request: Request, exc: projects.ProjectError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})

    @app.exception_handler(StageError)
    async def _stage_error(request: Request, exc: StageError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    # ------------------------------------------------------------- health ----

    @app.get("/api/health", dependencies=auth)
    async def health() -> dict:
        return {
            "ok": True,
            "app": "openmontage-api",
            "version": __version__,
            "auth_required": settings.auth_required,
            "max_upload_bytes": MAX_UPLOAD_BYTES,
            "llm": {
                "provider": settings.llm_provider,
                "model": settings.llm_model,
                "configured": settings.llm_configured,
            },
        }

    # ---------------------------------------------------------- catálogos ----

    @app.get("/api/pipelines", dependencies=auth)
    async def pipelines() -> list:
        return await asyncio.to_thread(projects.pipelines_catalog)

    @app.get("/api/providers", dependencies=auth)
    async def providers() -> dict:
        tools = await asyncio.to_thread(tools_bridge.catalog)
        caps = await asyncio.to_thread(tools_bridge.capabilities)
        return {
            "capabilities": caps,
            "tools": tools,
            "skipped_modules": tools_bridge.skipped_modules(),
        }

    # ----------------------------------------------------------- proyectos ----

    @app.post("/api/projects", dependencies=auth, status_code=201)
    async def create_project(payload: ProjectCreate) -> dict:
        created = await asyncio.to_thread(projects.create_project, payload.model_dump())
        project_id = created["project_id"]
        app.state.bus.publish(project_id, {"type": "project_created", "project_id": project_id})
        return created

    @app.get("/api/projects", dependencies=auth)
    async def list_projects() -> list:
        items = await asyncio.to_thread(projects.list_summaries)
        for item in items:
            try:
                item["job"] = app.state.jobs.state(item["project_id"])
            except Exception:
                pass
        return items

    @app.get("/api/projects/{project_id}", dependencies=auth)
    async def get_project(project_id: str) -> dict:
        state = await asyncio.to_thread(projects.board_state, project_id)
        return {
            "project_id": project_id,
            "project": state,
            "job": app.state.jobs.state(project_id),
            "request": projects.read_request(project_id),
            "messages": projects.read_messages(project_id),
        }

    @app.post("/api/projects/{project_id}/run", dependencies=auth)
    async def run_project(project_id: str) -> dict:
        if not settings.llm_configured:
            raise HTTPException(
                status_code=503,
                detail="LLM not configured on the server (OM_LLM_PROVIDER / OM_LLM_API_KEY / OM_LLM_MODEL)",
            )
        job = app.state.jobs.start(project_id)
        return {"ok": True, "job": job}

    @app.post("/api/projects/{project_id}/approve", dependencies=auth)
    async def approve_project(project_id: str, payload: ApproveRequest | None = None) -> dict:
        if not settings.llm_configured:
            raise HTTPException(status_code=503, detail="LLM not configured on the server")
        note = (payload.note if payload else None) or ""
        job = app.state.jobs.approve(project_id, note)
        return {"ok": True, "job": job}

    @app.post("/api/projects/{project_id}/message", dependencies=auth)
    async def send_message(project_id: str, payload: MessageRequest) -> dict:
        entry = await asyncio.to_thread(
            projects.append_message, project_id, "user", payload.text.strip()
        )
        app.state.bus.publish(project_id, {"type": "user_message", "text": payload.text.strip()[:1000]})
        return {"ok": True, "message": entry}

    @app.post("/api/projects/{project_id}/upload", dependencies=auth)
    async def upload_file(project_id: str, request: Request, filename: str = Query(min_length=1)) -> dict:
        """Guarda la subida en disco por bloques (sin cargarla entera en memoria)."""
        target, rel, safe_name = await asyncio.to_thread(
            projects.prepare_upload_target, project_id, filename
        )
        size = 0
        try:
            with open(target, "wb") as handle:
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        raise HTTPException(status_code=413, detail="file too large")
                    handle.write(chunk)
        except Exception:
            target.unlink(missing_ok=True)
            raise
        if size == 0:
            target.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail="empty body")
        info = {"path": rel, "size": size, "name": safe_name}
        app.state.bus.publish(project_id, {"type": "upload", **info})
        return info

    # --------------------------------------------------------------- eventos ----

    @app.get("/api/projects/{project_id}/events", dependencies=auth)
    async def project_events(project_id: str, request: Request) -> StreamingResponse:
        projects.safe_project_dir(project_id)
        bus: EventBus = app.state.bus
        bus.bind_loop(asyncio.get_running_loop())

        after_event_id = _parse_last_event_id(request)

        async def stream():
            queue = bus.subscribe(project_id, after_event_id)
            try:
                yield _sse({
                    "type": "hello",
                    "project_id": project_id,
                    "job": app.state.jobs.state(project_id),
                })
                while True:
                    if await request.is_disconnected():
                        return
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=SSE_HEARTBEAT_SECONDS)
                    except asyncio.TimeoutError:
                        yield _sse({"type": "heartbeat", "ts": time.time()})
                        continue
                    yield _sse(event, event.get("event_id"))
            finally:
                bus.unsubscribe(project_id, queue)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ----------------------------------------------------------------- medios ----

    @app.get("/api/projects/{project_id}/media/{file_path:path}", dependencies=auth)
    async def project_media(project_id: str, file_path: str) -> FileResponse:
        target = await asyncio.to_thread(projects.resolve_media, project_id, file_path)
        return FileResponse(target)

    @app.get("/api/projects/{project_id}/thumb/{file_path:path}", dependencies=auth)
    async def project_thumb(project_id: str, file_path: str, w: int = 640) -> FileResponse:
        target = await asyncio.to_thread(projects.resolve_media, project_id, file_path)
        cached = await asyncio.to_thread(projects.thumbnail_for, target, w)
        if cached is None:
            if target.suffix.lower() in projects.VIDEO_EXT:
                raise HTTPException(status_code=404, detail="no poster frame available")
            return FileResponse(target)
        return FileResponse(cached, media_type="image/jpeg")

    return app


app = create_app()
