"""Arranque del servidor: python -m mobile_api"""

from __future__ import annotations

import sys

from mobile_api.config import get_settings


def main() -> int:
    settings = get_settings()
    if not settings.auth_required and not settings.allow_no_auth:
        print(
            "ERROR: OM_API_TOKEN no está definido.\n"
            "Define un token largo y aleatorio en el .env del servidor:\n"
            "  OM_API_TOKEN=<token>\n"
            "Para desarrollo local sin token puedes usar OM_API_ALLOW_NO_AUTH=1.",
            file=sys.stderr,
        )
        return 2
    if not settings.auth_required:
        print("AVISO: servidor sin token (solo para desarrollo local).", file=sys.stderr)
    if not settings.llm_configured:
        print(
            "AVISO: LLM no configurado. Define OM_LLM_PROVIDER, OM_LLM_API_KEY y "
            "OM_LLM_MODEL en el .env; sin eso /run devuelve 503.",
            file=sys.stderr,
        )
    print(
        f"OpenMontage API escuchando en http://{settings.host}:{settings.port} "
        f"(proveedor LLM: {settings.llm_provider}, modelo: {settings.llm_model or '-'})",
        file=sys.stderr,
    )
    import uvicorn

    uvicorn.run(
        "mobile_api.server:app",
        host=settings.host,
        port=settings.port,
        log_level="info",
        proxy_headers=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
