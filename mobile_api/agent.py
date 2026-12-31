"""Agente automático: ejecuta y continúa las etapas de un pipeline."""

from __future__ import annotations

import asyncio
import json
import time
import traceback
from pathlib import Path
from typing import Any, Callable

from lib.checkpoint import (
    CheckpointValidationError,
    get_next_stage,
    read_checkpoint,
    write_checkpoint,
)
from lib.paths import PROJECTS_DIR, REPO_ROOT
from lib.pipeline_loader import load_pipeline_readonly
from schemas.artifacts import ARTIFACT_NAMES, validate_artifact

from mobile_api import projects, tools_bridge
from mobile_api.config import Settings
from mobile_api.llm import LLMClient, LLMError

SKILLS_DIR = REPO_ROOT / "skills"

# Artefactos que una etapa puede guardar además de los que declara 'produces'.
SUPPLEMENTARY_ARTIFACTS = {
    "final_review",
    "decision_log",
    "cost_log",
    "review",
    "source_media_review",
    "video_analysis_brief",
}

TOOL_DEFS: list[dict] = [
    {
        "name": "list_tools",
        "description": (
            "Busca herramientas de OpenMontage por texto o capacidad. "
            "Devuelve nombre, capacidad, proveedor, estado y descripción."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Texto a buscar"},
                "capability": {"type": "string", "description": "Familia de capacidad exacta"},
                "limit": {"type": "integer", "description": "Máximo de resultados (1-100)"},
            },
        },
    },
    {
        "name": "run_tool",
        "description": (
            "Ejecuta una herramienta de OpenMontage. Antes de usar una herramienta "
            "desconocida, consulta su esquema con list_tools (input_schema)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "tool_name": {"type": "string"},
                "inputs": {"type": "object", "description": "Entradas según input_schema"},
            },
            "required": ["tool_name"],
        },
    },
    {
        "name": "save_artifact",
        "description": (
            "Valida contra su esquema JSON y guarda un artefacto de la etapa en "
            "artifacts/<name>.json. Si la validación falla, corrige y reintenta."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Nombre del artefacto"},
                "data": {"type": "object", "description": "Contenido completo del artefacto"},
            },
            "required": ["name", "data"],
        },
    },
    {
        "name": "finish_stage",
        "description": "Termina la etapa actual con un resumen breve para el usuario.",
        "parameters": {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
        },
    },
]


class StageError(RuntimeError):
    """Error de ejecución del agente en una etapa."""


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n… (truncado)"


def _stage_skill_text(stage_def: dict) -> str:
    skill = (stage_def.get("skill") or "").strip()
    if not skill:
        return ""
    path = SKILLS_DIR / f"{skill}.md"
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _artifact_schema_text(names: list[str]) -> str:
    from schemas.artifacts import load_schema

    parts: list[str] = []
    for name in names:
        try:
            schema = load_schema(name)
        except Exception:
            continue
        parts.append(f"### Esquema de {name}\n```json\n{_truncate(json.dumps(schema, ensure_ascii=False), 5000)}\n```")
    return "\n\n".join(parts)


class StageRunner:
    """Ejecuta una etapa con el bucle del agente."""

    def __init__(
        self,
        project_id: str,
        stage: str,
        stage_def: dict,
        settings: Settings,
        emit: Callable[[str, dict | None], None],
    ) -> None:
        self.project_id = project_id
        self.stage = stage
        self.stage_def = stage_def
        self.settings = settings
        self.emit = emit
        self.project_dir = projects.safe_project_dir(project_id)
        self.marker = projects.project_marker(project_id)
        self.request = projects.read_request(project_id)
        self.pipeline_type = self.marker.get("pipeline_type") or self.request.get("pipeline") or ""
        self.saved: dict[str, dict] = {}
        self.summary = ""
        self.finished = False
        self.llm = LLMClient(settings)

    # ------------------------------------------------------------- prompt ----

    def _system_prompt(self) -> str:
        produces = list(self.stage_def.get("produces") or [])
        tools_available = list(self.stage_def.get("tools_available") or [])
        skill_text = _stage_skill_text(self.stage_def)
        schemas = _artifact_schema_text(produces)
        parts = [
            f'Eres el director de etapa "{self.stage}" del pipeline "{self.pipeline_type}" de OpenMontage.',
            f"Proyecto: {self.marker.get('title') or self.project_id} ({self.project_id}).",
            "Trabajas en modo automático: ejecutas la etapa completa sin pedir confirmación.",
            "",
            "Reglas:",
            "- Sigue la guía de la habilidad (skill) de la etapa, adaptada a estas reglas.",
            "- Para generar o procesar medios usa run_tool con herramientas de OpenMontage. "
            "Si no conoces una herramienta, consulta list_tools y respeta su input_schema.",
            "- Guarda cada artefacto que produce la etapa con save_artifact. "
            "El servidor lo valida contra su esquema JSON y lo guarda en artifacts/.",
            "- No escribas checkpoints ni archivos de estado: el servidor lo hace al llamar finish_stage.",
            f"- Todas las rutas deben estar dentro de este directorio: {self.project_dir}",
            f"  · medios generados: {self.project_dir}/assets/  · renders: {self.project_dir}/renders/",
            f"- El material que subió el usuario está en {self.project_dir}/uploads/.",
            "- Cuando la etapa esté completa, llama a finish_stage con un resumen breve.",
            "- Escribe el contenido en el idioma del usuario (por defecto español).",
            "",
            f"Etapa: {self.stage}",
            f"Artefactos requeridos (produces): {produces or '(ninguno declarado)'}",
            f"Herramientas sugeridas por el manifiesto: {tools_available or '(ninguna; usa list_tools)'}",
        ]
        criteria = self.stage_def.get("success_criteria")
        if criteria:
            parts.append("Criterios de éxito:")
            parts.extend(f"- {item}" for item in criteria)
        review_focus = self.stage_def.get("review_focus")
        if review_focus:
            parts.append("Criterios de revisión:")
            parts.extend(f"- {item}" for item in review_focus)
        if schemas:
            parts.append("")
            parts.append(schemas)
        if skill_text:
            parts.append("")
            parts.append(f"--- Habilidad de la etapa ({self.stage_def.get('skill')}) ---")
            parts.append(_truncate(skill_text, 14000))
        return "\n".join(parts)

    def _user_prompt(self) -> str:
        request = self.request
        lines = [
            "Ejecuta la etapa actual ahora.",
            "",
            f"Título: {request.get('title') or self.marker.get('title') or self.project_id}",
            f"Pipeline: {self.pipeline_type}",
        ]
        for key, label in (
            ("notes", "Indicaciones"),
            ("platform", "Plataforma"),
            ("duration_seconds", "Duración objetivo (s)"),
            ("reference_url", "Video de referencia"),
            ("style_playbook", "Estilo"),
        ):
            value = request.get(key)
            if value not in (None, ""):
                lines.append(f"{label}: {value}")

        messages = projects.read_messages(self.project_id, limit=10)
        user_messages = [item for item in messages if item.get("role") == "user" and item.get("text")]
        if user_messages:
            lines.append("")
            lines.append("Mensajes del usuario:")
            for item in user_messages:
                lines.append(f"- {_truncate(str(item['text']), 1500)}")

        completed = self._previous_artifacts()
        if completed:
            lines.append("")
            lines.append("Etapas ya completadas y artefactos:")
            for stage_name, names, preview in completed:
                lines.append(f"- {stage_name}: {', '.join(names) if names else '(sin artefactos)'}")
                if preview:
                    lines.append(_truncate(preview, 2500))

        uploads_dir = self.project_dir / "uploads"
        if uploads_dir.is_dir():
            files = sorted(p.name for p in uploads_dir.iterdir() if p.is_file())
            if files:
                lines.append("")
                lines.append(f"Archivos subidos por el usuario: {', '.join(files[:30])}")
        return "\n".join(lines)

    def _previous_artifacts(self) -> list[tuple[str, list[str], str]]:
        info: list[tuple[str, list[str], str]] = []
        try:
            manifest = load_pipeline_readonly(self.pipeline_type)
            stage_names = [s["name"] for s in manifest.get("stages", []) if isinstance(s, dict) and s.get("name")]
        except Exception:
            stage_names = []
        for name in stage_names:
            if name == self.stage:
                break
            try:
                checkpoint = read_checkpoint(PROJECTS_DIR, self.project_id, name)
            except Exception:
                checkpoint = None
            if not checkpoint or checkpoint.get("status") != "completed":
                continue
            artifacts = checkpoint.get("artifacts") or {}
            names = list(artifacts.keys())
            preview = ""
            for key in ("research_brief", "proposal_packet", "brief", "script", "scene_plan", "render_report"):
                if key in artifacts and isinstance(artifacts[key], dict):
                    preview = f"Resumen de {key}:\n{json.dumps(artifacts[key], ensure_ascii=False, default=str)}\n"
                    break
            info.append((name, names, preview))
        return info[-4:]

    # -------------------------------------------------------------- tools ----

    async def _handle(self, name: str, args: dict) -> tuple[str, bool]:
        if name == "list_tools":
            try:
                limit = int(args.get("limit") or 40)
            except (TypeError, ValueError):
                limit = 40
            matches = await asyncio.to_thread(
                tools_bridge.find_tools, str(args.get("query") or ""), str(args.get("capability") or ""), limit
            )
            if not matches:
                return "No se encontraron herramientas con esa búsqueda.", False
            lines = [
                f"{item['name']} [{item['capability']} / {item['provider']} / {item['runtime']} / {item['status']}] — {item['description']}"
                for item in matches
            ]
            return "\n".join(lines), False

        if name == "run_tool":
            tool_name = str(args.get("tool_name") or "").strip()
            if not tool_name:
                return "Falta tool_name.", True
            inputs = args.get("inputs") if isinstance(args.get("inputs"), dict) else {}
            inputs = dict(inputs)
            inputs.setdefault("project_dir", str(self.project_dir))
            spec = await asyncio.to_thread(tools_bridge.tool_spec, tool_name)
            if spec is None:
                return f"Herramienta desconocida: {tool_name!r}. Usa list_tools para buscar.", True
            self.emit("tool_started", {"stage": self.stage, "tool": tool_name})
            payload = await asyncio.to_thread(tools_bridge.run_tool, tool_name, inputs)
            self.emit("tool_finished", {
                "stage": self.stage,
                "tool": tool_name,
                "success": bool(payload.get("success")),
                "error": payload.get("error"),
            })
            return tools_bridge.result_to_text(payload), not bool(payload.get("success"))

        if name == "save_artifact":
            artifact_name = str(args.get("name") or "").strip()
            data = args.get("data")
            return self._save_artifact(artifact_name, data)

        if name == "finish_stage":
            summary = str(args.get("summary") or "").strip()
            missing = [
                artifact for artifact in (self.stage_def.get("produces") or [])
                if artifact not in self.saved
            ]
            if missing:
                return (
                    f"Aún faltan artefactos requeridos: {missing}. "
                    "Guárdalos con save_artifact antes de llamar finish_stage."
                ), True
            self.finished = True
            self.summary = summary or "Etapa completada."
            return "Etapa marcada como completa.", False

        return f"Herramienta del agente desconocida: {name!r}", True

    def _save_artifact(self, name: str, data: Any) -> tuple[str, bool]:
        if name not in ARTIFACT_NAMES:
            return f"Artefacto desconocido: {name!r}. Válidos: {', '.join(ARTIFACT_NAMES)}", True
        if not isinstance(data, dict):
            return "data debe ser un objeto JSON.", True
        allowed = set(self.stage_def.get("produces") or [])
        if allowed and name not in allowed and name not in SUPPLEMENTARY_ARTIFACTS:
            return (
                f"El artefacto {name!r} no corresponde a esta etapa. "
                f"Permitidos: {sorted(allowed | SUPPLEMENTARY_ARTIFACTS)}"
            ), True
        try:
            validate_artifact(name, data)
        except Exception as exc:
            return f"Validación fallida para {name}: {exc}", True
        target = self.project_dir / "artifacts" / f"{name}.json"
        projects.write_json_atomic(target, data)
        self.saved[name] = data
        self.emit("artifact_saved", {"stage": self.stage, "artifact": name})
        return f"Artefacto {name} guardado y válido.", False

    # ---------------------------------------------------------------- run ----

    async def run(self) -> dict:
        messages = self.llm.initial_messages(self._system_prompt(), self._user_prompt())
        deadline = time.monotonic() + self.settings.max_wall_minutes * 60
        nudge = (
            "Continúa: usa las herramientas disponibles. Cuando termines, llama a finish_stage."
        )
        for step in range(1, self.settings.max_steps + 1):
            if time.monotonic() > deadline:
                raise StageError(
                    f"se superó el tiempo máximo de la etapa ({self.settings.max_wall_minutes} min)"
                )
            try:
                text, calls = await asyncio.to_thread(self.llm.step, messages, TOOL_DEFS)
            except LLMError as exc:
                raise StageError(str(exc)) from exc
            if text:
                self.emit("agent_message", {"stage": self.stage, "step": step, "text": text[:4000]})
            if not calls:
                self.llm.add_user_text(messages, nudge)
                continue
            results: list[dict] = []
            for call in calls:
                output, is_error = await self._handle(call["name"], call.get("input") or {})
                results.append({
                    "id": call["id"],
                    "name": call["name"],
                    "content": output,
                    "is_error": is_error,
                })
            self.llm.add_tool_results(messages, results)
            if self.finished:
                return {"summary": self.summary, "artifacts": dict(self.saved)}
        raise StageError(f"se alcanzó el límite de pasos del agente ({self.settings.max_steps})")


# ------------------------------------------------------------ pipeline ----

async def run_until_pause(
    project_id: str,
    emit: Callable[[str, dict | None], None],
    settings: Settings,
) -> dict:
    """Avanza por las etapas hasta completar, necesitar aprobación o fallar."""
    marker = projects.project_marker(project_id)
    pipeline_type = marker.get("pipeline_type") or ""
    if not pipeline_type:
        raise StageError("el proyecto no tiene pipeline_type")
    manifest = load_pipeline_readonly(pipeline_type)
    stage_defs = {
        stage["name"]: stage
        for stage in manifest.get("stages", [])
        if isinstance(stage, dict) and stage.get("name")
    }
    policy = manifest.get("default_checkpoint_policy", "guided") or "guided"
    style_playbook = marker.get("style_playbook")

    while True:
        stage = get_next_stage(PROJECTS_DIR, project_id, pipeline_type)
        if not stage:
            return {"status": "completed", "stage": None, "message": "Pipeline completo."}
        try:
            checkpoint = read_checkpoint(PROJECTS_DIR, project_id, stage)
        except (CheckpointValidationError, Exception):
            checkpoint = None
        if checkpoint and checkpoint.get("status") == "awaiting_human":
            return {
                "status": "awaiting_human",
                "stage": stage,
                "message": "La etapa espera aprobación del usuario.",
            }
        stage_def = stage_defs.get(stage, {"name": stage})
        emit("stage_started", {"stage": stage})
        try:
            write_checkpoint(
                PROJECTS_DIR, project_id, stage, "in_progress", {},
                pipeline_type=pipeline_type, style_playbook=style_playbook,
                checkpoint_policy=policy,
            )
        except Exception:
            pass

        runner = StageRunner(project_id, stage, stage_def, settings, emit)
        try:
            result = await runner.run()
        except (StageError, LLMError) as exc:
            return _fail_stage(project_id, stage, str(exc), pipeline_type, style_playbook, policy, emit)
        except Exception as exc:  # inesperado: se guarda y se informa
            detail = f"{type(exc).__name__}: {exc}"
            emit("agent_traceback", {"stage": stage, "traceback": traceback.format_exc()[-3000:]})
            return _fail_stage(project_id, stage, detail, pipeline_type, style_playbook, policy, emit)

        artifacts = result["artifacts"]
        gated = bool(stage_def.get("human_approval_default", False))
        metadata = {"agent_summary": result["summary"][:4000]}
        try:
            if gated:
                write_checkpoint(
                    PROJECTS_DIR, project_id, stage, "awaiting_human", artifacts,
                    pipeline_type=pipeline_type, style_playbook=style_playbook,
                    checkpoint_policy=policy, human_approval_required=True,
                    human_approved=False, metadata=metadata,
                )
                emit("stage_awaiting_human", {"stage": stage, "summary": result["summary"][:2000]})
                return {"status": "awaiting_human", "stage": stage, "message": result["summary"]}
            write_checkpoint(
                PROJECTS_DIR, project_id, stage, "completed", artifacts,
                pipeline_type=pipeline_type, style_playbook=style_playbook,
                checkpoint_policy=policy, human_approval_required=False,
                human_approved=False, metadata=metadata,
            )
        except Exception as exc:
            return _fail_stage(
                project_id, stage, f"no se pudo guardar el checkpoint: {exc}",
                pipeline_type, style_playbook, policy, emit,
            )
        emit("stage_completed", {"stage": stage, "summary": result["summary"][:2000]})


def _fail_stage(
    project_id: str,
    stage: str,
    error: str,
    pipeline_type: str,
    style_playbook: str | None,
    policy: str,
    emit: Callable[[str, dict | None], None],
) -> dict:
    try:
        write_checkpoint(
            PROJECTS_DIR, project_id, stage, "failed", {},
            pipeline_type=pipeline_type, style_playbook=style_playbook,
            checkpoint_policy=policy, error=error[:2000],
        )
    except Exception:
        pass
    emit("stage_failed", {"stage": stage, "error": error[:2000]})
    return {"status": "failed", "stage": stage, "message": error}


def approve_stage(project_id: str, note: str = "") -> dict:
    """Aprueba una etapa que está en awaiting_human y la marca como completa."""
    marker = projects.project_marker(project_id)
    pipeline_type = marker.get("pipeline_type") or ""
    if not pipeline_type:
        raise StageError("el proyecto no tiene pipeline_type")
    manifest = load_pipeline_readonly(pipeline_type)
    stage = get_next_stage(PROJECTS_DIR, project_id, pipeline_type)
    if not stage:
        raise StageError("el pipeline ya está completo")
    try:
        checkpoint = read_checkpoint(PROJECTS_DIR, project_id, stage)
    except Exception:
        checkpoint = None
    if not checkpoint or checkpoint.get("status") != "awaiting_human":
        raise StageError(f"la etapa {stage!r} no espera aprobación")

    artifacts = dict(checkpoint.get("artifacts") or {})
    if stage == "proposal":
        packet = artifacts.get("proposal_packet")
        if isinstance(packet, dict):
            approval = dict(packet.get("approval") or {})
            if approval.get("status") not in ("approved", "approved_with_changes"):
                approval["status"] = "approved"
                if note:
                    approval["user_notes"] = note
                packet = dict(packet)
                packet["approval"] = approval
                artifacts["proposal_packet"] = packet
                projects.write_json_atomic(
                    projects.safe_project_dir(project_id) / "artifacts" / "proposal_packet.json",
                    packet,
                )
    if note:
        projects.append_message(project_id, "user", f"[Aprobación de {stage}] {note}")

    try:
        write_checkpoint(
            PROJECTS_DIR, project_id, stage, "completed", artifacts,
            pipeline_type=pipeline_type,
            style_playbook=marker.get("style_playbook"),
            checkpoint_policy=checkpoint.get("checkpoint_policy", "guided"),
            human_approval_required=True,
            human_approved=True,
            metadata=checkpoint.get("metadata"),
        )
    except Exception as exc:
        raise StageError(f"no se pudo aprobar la etapa: {exc}") from exc
    return {"stage": stage}
