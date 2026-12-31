"""Acceso a proyectos: creación, estado, mensajes, medios y miniaturas."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from lib.checkpoint import init_project
from lib.paths import PROJECTS_DIR, REPO_ROOT
from lib.pipeline_loader import list_pipelines, load_pipeline_readonly

THUMB_CACHE_DIR = REPO_ROOT / ".backlot" / "thumbs"
THUMB_WIDTHS = (320, 640, 960)
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}
VIDEO_EXT = {".mp4", ".webm", ".mov"}

PROJECT_MARKER = "project.json"
REQUEST_FILE = "request.json"
MESSAGES_FILE = "agent_messages.jsonl"
STATE_FILE = "agent_state.json"


class ProjectError(Exception):
    status_code = 400


class ProjectNotFound(ProjectError):
    status_code = 404


class ProjectConflict(ProjectError):
    status_code = 409


# ---------------------------------------------------------------- helpers ----

def _valid_project_id(project_id: str) -> bool:
    if not project_id or project_id in (".", ".."):
        return False
    return not any(c in project_id for c in "/\\:")


def safe_project_dir(project_id: str, *, must_exist: bool = True) -> Path:
    if not _valid_project_id(project_id):
        raise ProjectError("invalid project id")
    directory = PROJECTS_DIR / project_id
    if must_exist and not directory.is_dir():
        raise ProjectNotFound(f"unknown project: {project_id}")
    return directory


def read_json(path: Path, default: Any = None) -> Any:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return default


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False, default=str)
    tmp.replace(path)


def slugify(text: str) -> str:
    text = text.lower().strip()
    text = "".join(c if c.isalnum() else "-" for c in text)
    text = re.sub(r"-+", "-", text).strip("-")
    return text[:40] or "proyecto"


def project_marker(project_id: str) -> dict:
    directory = safe_project_dir(project_id)
    marker = read_json(directory / PROJECT_MARKER, {})
    return marker if isinstance(marker, dict) else {}


def read_request(project_id: str) -> dict:
    data = read_json(safe_project_dir(project_id) / REQUEST_FILE, {})
    return data if isinstance(data, dict) else {}


def append_message(project_id: str, role: str, text: str) -> dict:
    directory = safe_project_dir(project_id)
    entry = {
        "role": role,
        "text": text,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    with open(directory / MESSAGES_FILE, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def read_messages(project_id: str, limit: int = 20) -> list[dict]:
    path = safe_project_dir(project_id) / MESSAGES_FILE
    if not path.is_file():
        return []
    messages: list[dict] = []
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    messages.append(item)
    except OSError:
        return []
    return messages[-limit:]


# ------------------------------------------------------------- proyectos ----

def pipelines_catalog() -> list[dict]:
    catalog: list[dict] = []
    for name in sorted(list_pipelines()):
        try:
            manifest = load_pipeline_readonly(name)
        except Exception as exc:
            catalog.append({"name": name, "error": str(exc), "stages": []})
            continue
        stages = []
        for stage in manifest.get("stages", []) or []:
            if not isinstance(stage, dict) or not stage.get("name"):
                continue
            stages.append({
                "name": stage["name"],
                "skill": stage.get("skill"),
                "produces": list(stage.get("produces") or []),
                "tools_available": list(stage.get("tools_available") or []),
                "human_approval_default": bool(stage.get("human_approval_default", False)),
                "checkpoint_required": bool(stage.get("checkpoint_required", False)),
            })
        catalog.append({
            "name": name,
            "description": (manifest.get("description") or "").strip(),
            "category": manifest.get("category"),
            "stability": manifest.get("stability"),
            "default_checkpoint_policy": manifest.get("default_checkpoint_policy"),
            "stages": stages,
        })
    return catalog


def create_project(payload: dict) -> dict:
    title = (payload.get("title") or "").strip()
    pipeline = (payload.get("pipeline") or "").strip()
    if not title:
        raise ProjectError("title is required")
    if len(title) > 200:
        raise ProjectError("title is too long (max 200)")
    known = set(list_pipelines())
    if pipeline not in known:
        raise ProjectError(f"unknown pipeline: {pipeline!r}")

    style_playbook = (payload.get("style_playbook") or "").strip() or None
    series = (payload.get("series") or "").strip() or None
    project_id = f"{slugify(title)}-{uuid.uuid4().hex[:6]}"

    try:
        init_project(
            project_id,
            title=title,
            pipeline_type=pipeline,
            style_playbook=style_playbook,
            series=series,
        )
    except Exception as exc:
        raise ProjectError(f"could not create project: {exc}") from exc

    request = {
        "title": title,
        "pipeline": pipeline,
        "style_playbook": style_playbook,
        "series": series,
        "notes": (payload.get("notes") or "").strip(),
        "platform": (payload.get("platform") or "").strip() or None,
        "duration_seconds": payload.get("duration_seconds"),
        "reference_url": (payload.get("reference_url") or "").strip() or None,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    write_json_atomic(safe_project_dir(project_id) / REQUEST_FILE, request)
    if request["notes"]:
        append_message(project_id, "user", request["notes"])
    return {"project_id": project_id, "project": request}


def list_summaries() -> list[dict]:
    from backlot.state import summarize_project

    if not PROJECTS_DIR.is_dir():
        return []
    summaries: list[dict] = []
    for entry in sorted(PROJECTS_DIR.iterdir()):
        if not entry.is_dir() or entry.name.startswith(("_", ".")):
            continue
        try:
            summaries.append(summarize_project(entry))
        except Exception as exc:
            summaries.append({
                "project_id": entry.name,
                "title": entry.name,
                "pipeline_type": "unknown",
                "has_pipeline_state": False,
                "error": f"unreadable: {exc}",
            })
    summaries.sort(key=lambda s: (not s.get("live"), -(s.get("last_activity") or 0)))
    return summaries


def board_state(project_id: str) -> dict:
    from backlot.state import load_board_state

    directory = safe_project_dir(project_id)
    return load_board_state(directory)


def prepare_upload_target(project_id: str, filename: str) -> tuple[Path, str, str]:
    """Reserva un destino seguro en uploads/ y devuelve (destino, ruta relativa, nombre)."""
    directory = safe_project_dir(project_id)
    raw_name = Path(filename or "upload.bin").name
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).strip("._") or "upload.bin"
    if "." not in safe_name:
        safe_name += ".bin"
    target_dir = directory / "uploads"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{uuid.uuid4().hex[:8]}_{safe_name}"
    rel = target.relative_to(directory).as_posix()
    return target, rel, safe_name


def save_upload(project_id: str, filename: str, data: bytes) -> dict:
    target, rel, safe_name = prepare_upload_target(project_id, filename)
    target.write_bytes(data)
    return {"path": rel, "size": len(data), "name": safe_name}


def resolve_media(project_id: str, rel_path: str) -> Path:
    directory = safe_project_dir(project_id)
    target = (directory / rel_path).resolve()
    try:
        target.relative_to(directory.resolve())
    except ValueError as exc:
        raise ProjectError("path escapes project") from exc
    if not target.is_file():
        raise ProjectNotFound("media not found")
    return target


def thumbnail_for(source: Path, width: int = 640) -> Optional[Path]:
    """Devuelve una miniatura JPEG en caché de una imagen o póster de video."""
    suffix = source.suffix.lower()
    is_image = suffix in IMAGE_EXT
    is_video = suffix in VIDEO_EXT
    if not (is_image or is_video):
        return None
    width = min(THUMB_WIDTHS, key=lambda value: abs(value - width))
    try:
        stat = source.stat()
        key = hashlib.sha1(
            f"{source}|{stat.st_mtime_ns}|{stat.st_size}|{width}".encode()
        ).hexdigest()[:20]
        cached = THUMB_CACHE_DIR / f"{key}.jpg"
        if cached.is_file():
            return cached
        THUMB_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = THUMB_CACHE_DIR / f"{key}.{uuid.uuid4().hex[:8]}.tmp.jpg"
        if is_video:
            result = subprocess.run(
                [
                    "ffmpeg", "-y", "-loglevel", "error", "-ss", "1.5",
                    "-i", str(source), "-frames:v", "1",
                    "-vf", f"scale={width}:-2", str(tmp),
                ],
                capture_output=True,
                timeout=30,
            )
            if result.returncode != 0 or not tmp.is_file():
                return None
        else:
            from PIL import Image

            with Image.open(source) as image:
                image = image.convert("RGB")
                image.thumbnail((width, width * 3))
                image.save(tmp, "JPEG", quality=82)
        tmp.replace(cached)
        return cached
    except Exception:
        return None
