"""Puente entre el agente y el registro de herramientas de OpenMontage."""

from __future__ import annotations

import importlib
import json
import pkgutil
import sys
import threading
from typing import Any, Optional

_lock = threading.Lock()
_discovered = False
_skipped: list[dict] = []
_catalog_cache: Optional[list[dict]] = None


def _register_module(registry: Any, module: Any) -> None:
    try:
        registry.register_module(module)
    except Exception as exc:  # una herramienta rota no debe tumbar el registro
        _skipped.append({
            "module": getattr(module, "__name__", "?"),
            "error": f"{type(exc).__name__}: {exc}",
        })


def ensure_discovered() -> None:
    """Descubre las herramientas de forma tolerante.

    El discover() oficial aborta si un módulo opcional falla al importar
    (por ejemplo falta 'websockets'). Aquí se importa módulo a módulo y se
    omite el que falle, dejando constancia en skipped_modules.
    """
    global _discovered
    with _lock:
        if _discovered:
            return
        from tools.tool_registry import registry

        try:
            registry._load_dotenv()  # type: ignore[attr-defined]
        except Exception:
            pass
        try:
            import tools as tools_package
        except Exception as exc:
            _skipped.append({"module": "tools", "error": f"{type(exc).__name__}: {exc}"})
            _discovered = True
            return

        for info in pkgutil.walk_packages(tools_package.__path__, "tools."):
            if info.name.endswith((".base_tool", ".tool_registry")):
                continue
            try:
                importlib.import_module(info.name)
            except Exception as exc:
                _skipped.append({
                    "module": info.name,
                    "error": f"{type(exc).__name__}: {exc}",
                })

        for name, module in list(sys.modules.items()):
            if module is None or not name.startswith("tools."):
                continue
            if name.endswith((".base_tool", ".tool_registry")):
                continue
            _register_module(registry, module)

        _discovered = True


def _first_sentence(text: str, limit: int = 240) -> str:
    text = " ".join((text or "").split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def _tool_summary(tool: Any) -> dict:
    description = getattr(tool, "description", None) or tool.__doc__ or ""
    status = ""
    try:
        status = tool.get_status().value
    except Exception:
        pass
    return {
        "name": tool.name,
        "capability": getattr(tool, "capability", ""),
        "provider": getattr(tool, "provider", ""),
        "tier": getattr(getattr(tool, "tier", None), "value", str(getattr(tool, "tier", ""))),
        "runtime": getattr(getattr(tool, "runtime", None), "value", str(getattr(tool, "runtime", ""))),
        "stability": getattr(getattr(tool, "stability", None), "value", str(getattr(tool, "stability", ""))),
        "status": status,
        "description": _first_sentence(description),
    }


def catalog() -> list[dict]:
    global _catalog_cache
    ensure_discovered()
    with _lock:
        if _catalog_cache is not None:
            return _catalog_cache
    from tools.tool_registry import registry

    tools = [_tool_summary(tool) for tool in registry._tools.values()]  # noqa: SLF001
    tools.sort(key=lambda item: (item["capability"], item["name"]))
    with _lock:
        _catalog_cache = tools
    return tools


def skipped_modules() -> list[dict]:
    ensure_discovered()
    return list(_skipped)


def capabilities() -> dict:
    counts: dict[str, dict[str, Any]] = {}
    for tool in catalog():
        cap = tool["capability"] or "other"
        entry = counts.setdefault(cap, {"total": 0, "available": 0, "tools": []})
        entry["total"] += 1
        if tool["status"] == "available":
            entry["available"] += 1
        entry["tools"].append(tool["name"])
    return counts


def find_tools(query: str = "", capability: str = "", limit: int = 40) -> list[dict]:
    query = (query or "").strip().lower()
    capability = (capability or "").strip().lower()
    matches: list[dict] = []
    for tool in catalog():
        if capability and tool["capability"].lower() != capability:
            continue
        if query:
            haystack = " ".join(
                str(tool.get(key, "")) for key in ("name", "capability", "provider", "description")
            ).lower()
            if not all(word in haystack for word in query.split()):
                continue
        matches.append(tool)
    return matches[: max(1, min(int(limit or 40), 100))]


def tool_spec(name: str) -> Optional[dict]:
    from tools.tool_registry import registry

    ensure_discovered()
    tool = registry.get(name)
    if tool is None:
        return None
    spec = _tool_summary(tool)
    spec["input_schema"] = getattr(tool, "input_schema", None) or {}
    spec["output_schema"] = getattr(tool, "output_schema", None) or {}
    dependencies = getattr(tool, "dependencies", None)
    if isinstance(dependencies, (list, tuple, set)):
        spec["dependencies"] = [str(item) for item in dependencies]
    return spec


def _to_jsonable(value: Any) -> Any:
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return json.loads(json.dumps(value, default=str))


def _truncate(text: str, limit: int = 20000) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… (truncado, {len(text)} caracteres en total)"


def run_tool(name: str, inputs: dict, timeout_hint: Optional[float] = None) -> dict:
    """Ejecuta una herramienta registrada y devuelve un resultado serializable."""
    from tools.tool_registry import registry

    ensure_discovered()
    tool = registry.get(name)
    if tool is None:
        return {"success": False, "error": f"unknown tool: {name!r}"}
    if not isinstance(inputs, dict):
        return {"success": False, "error": "inputs must be a JSON object"}
    try:
        result = tool.execute(inputs)
    except Exception as exc:
        return {"success": False, "error": f"{type(exc).__name__}: {exc}"}
    payload = {
        "success": bool(getattr(result, "success", False)),
        "data": _to_jsonable(getattr(result, "data", {}) or {}),
        "artifacts": list(getattr(result, "artifacts", []) or []),
        "error": getattr(result, "error", None),
        "cost_usd": getattr(result, "cost_usd", None),
        "duration_seconds": getattr(result, "duration_seconds", None),
        "model": getattr(result, "model", None),
    }
    return payload


def result_to_text(payload: dict) -> str:
    """Convierte el resultado de una herramienta en texto compacto para el LLM."""
    compact = {
        "success": payload.get("success"),
        "error": payload.get("error"),
        "data": payload.get("data"),
        "artifacts": payload.get("artifacts"),
        "cost_usd": payload.get("cost_usd"),
        "model": payload.get("model"),
    }
    return _truncate(json.dumps(_to_jsonable(compact), ensure_ascii=False))
