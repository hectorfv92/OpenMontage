"""Gestión de trabajos en segundo plano (un agente por proyecto)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

from mobile_api import agent, projects
from mobile_api.config import Settings
from mobile_api.events import EventBus


class JobManager:
    def __init__(self, bus: EventBus, settings: Settings) -> None:
        self.bus = bus
        self.settings = settings
        self._tasks: dict[str, asyncio.Task] = {}
        self._states: dict[str, dict] = {}

    def _state_path(self, project_id: str) -> Path:
        return projects.safe_project_dir(project_id) / projects.STATE_FILE

    def state(self, project_id: str) -> dict:
        if project_id in self._states:
            return dict(self._states[project_id])
        data = projects.read_json(self._state_path(project_id), None)
        if isinstance(data, dict):
            if data.get("status") == "running" and not self.is_running(project_id):
                # El servidor se reinició a mitad de un trabajo: no hay tarea viva.
                data = {
                    **data,
                    "status": "interrupted",
                    "message": "El servidor se reinició; pulsa Continuar para retomar.",
                }
            return data
        return {
            "project_id": project_id,
            "status": "idle",
            "current_stage": None,
            "message": "",
            "updated_at": None,
        }

    def _set_state(
        self, project_id: str, status: str, current_stage: str | None, message: str
    ) -> dict:
        state = {
            "project_id": project_id,
            "status": status,
            "current_stage": current_stage,
            "message": message,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        self._states[project_id] = state
        try:
            projects.write_json_atomic(self._state_path(project_id), state)
        except Exception:
            pass
        self.bus.publish(project_id, {"type": "job", **state})
        return state

    def is_running(self, project_id: str) -> bool:
        task = self._tasks.get(project_id)
        return task is not None and not task.done()

    def start(self, project_id: str) -> dict:
        projects.safe_project_dir(project_id)
        if self.is_running(project_id):
            return self.state(project_id)
        self._set_state(project_id, "running", None, "Iniciando agente")
        self._tasks[project_id] = asyncio.create_task(self._run(project_id))
        return self.state(project_id)

    def approve(self, project_id: str, note: str = "") -> dict:
        projects.safe_project_dir(project_id)
        if self.is_running(project_id):
            raise projects.ProjectConflict("job is running")
        result = agent.approve_stage(project_id, note)
        self.bus.publish(project_id, {"type": "stage_approved", "stage": result["stage"]})
        return self.start(project_id)

    async def _run(self, project_id: str) -> None:
        loop = asyncio.get_running_loop()
        self.bus.bind_loop(loop)

        def emit(event_type: str, payload: dict | None = None) -> None:
            event = {"type": event_type}
            if payload:
                event.update(payload)
            self.bus.publish(project_id, event)

        try:
            result = await agent.run_until_pause(project_id, emit, self.settings)
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            self._set_state(project_id, "failed", None, message)
            emit("job_finished", {"status": "failed", "stage": None, "message": message})
            return
        status = result.get("status") or "failed"
        message = result.get("message") or ""
        stage = result.get("stage")
        self._set_state(project_id, status, stage, message)
        emit("job_finished", {"status": status, "stage": stage, "message": message[:2000]})
