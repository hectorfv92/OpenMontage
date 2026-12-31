"""Configuración del servidor, leída de variables de entorno y del .env."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_PROVIDER = "anthropic"
DEFAULT_BASE_URLS = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "ollama": "http://127.0.0.1:11434/v1",
}
DEFAULT_MODELS = {
    "anthropic": "claude-sonnet-4-5",
    "openai": "gpt-4.1",
    "openrouter": "",
    "ollama": "qwen2.5:14b",
}


@dataclass(frozen=True)
class Settings:
    token: str
    allow_no_auth: bool
    host: str
    port: int
    llm_provider: str
    llm_api_key: str
    llm_model: str
    llm_base_url: str
    max_steps: int
    max_wall_minutes: float

    @property
    def auth_required(self) -> bool:
        return bool(self.token)

    @property
    def llm_configured(self) -> bool:
        if self.llm_provider == "ollama":
            return bool(self.llm_model)
        return bool(self.llm_api_key and self.llm_model)


def load_dotenv(path: Path) -> None:
    """Carga un archivo .env sin sobrescribir variables ya definidas."""
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if value[:1] in ("'", '"'):
            quote = value[0]
            end = value.find(quote, 1)
            value = value[1:end] if end != -1 else value[1:]
        else:
            match = re.search(r"(^|\s)#", value)
            if match:
                value = value[: match.start()]
            value = value.strip()
        if key and not os.environ.get(key, "").strip():
            os.environ[key] = value


def get_settings() -> Settings:
    load_dotenv(REPO_ROOT / ".env")
    provider = (os.environ.get("OM_LLM_PROVIDER") or DEFAULT_PROVIDER).strip().lower()
    base_url = (os.environ.get("OM_LLM_BASE_URL") or DEFAULT_BASE_URLS.get(provider, "")).rstrip("/")
    model = (os.environ.get("OM_LLM_MODEL") or DEFAULT_MODELS.get(provider, "")).strip()
    api_key = (os.environ.get("OM_LLM_API_KEY") or "").strip()
    return Settings(
        token=(os.environ.get("OM_API_TOKEN") or "").strip(),
        allow_no_auth=(os.environ.get("OM_API_ALLOW_NO_AUTH") or "").strip() == "1",
        host=(os.environ.get("OM_API_HOST") or "0.0.0.0").strip(),
        port=int(os.environ.get("OM_API_PORT") or "4760"),
        llm_provider=provider,
        llm_api_key=api_key,
        llm_model=model,
        llm_base_url=base_url,
        max_steps=int(os.environ.get("OM_AGENT_MAX_STEPS") or "40"),
        max_wall_minutes=float(os.environ.get("OM_AGENT_MAX_WALL_MINUTES") or "30"),
    )
