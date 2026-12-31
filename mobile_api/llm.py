"""Cliente LLM mínimo: Anthropic Messages y OpenAI-compatible (chat completions)."""

from __future__ import annotations

import json
from typing import Any

import requests

from mobile_api.config import Settings


class LLMError(RuntimeError):
    pass


class LLMClient:
    def __init__(self, settings: Settings) -> None:
        self.kind = "anthropic" if settings.llm_provider == "anthropic" else "openai"
        self.base_url = settings.llm_base_url.rstrip("/")
        self.model = settings.llm_model
        self.api_key = settings.llm_api_key
        self._system = ""

    # ------------------------------------------------------------ messages ----

    def initial_messages(self, system: str, user: str) -> list[dict]:
        self._system = system
        if self.kind == "anthropic":
            return [{"role": "user", "content": user}]
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]

    # --------------------------------------------------------------- calls ----

    def _post(self, url: str, headers: dict, body: dict) -> dict:
        try:
            response = requests.post(url, headers=headers, json=body, timeout=(15, 300))
        except requests.RequestException as exc:
            raise LLMError(f"LLM request failed: {exc}") from exc
        if response.status_code >= 400:
            detail = response.text[:1500]
            raise LLMError(f"LLM HTTP {response.status_code}: {detail}")
        try:
            return response.json()
        except ValueError as exc:
            raise LLMError(f"LLM returned invalid JSON: {response.text[:500]}") from exc

    def step(self, messages: list[dict], tools: list[dict]) -> tuple[str, list[dict]]:
        """Un turno del modelo. Añade el mensaje del asistente a 'messages'.

        Devuelve (texto, llamadas) donde cada llamada es
        {"id": str, "name": str, "input": dict}.
        """
        if self.kind == "anthropic":
            body: dict[str, Any] = {
                "model": self.model,
                "max_tokens": 8000,
                "system": self._system,
                "messages": messages,
            }
            if tools:
                body["tools"] = [
                    {
                        "name": tool["name"],
                        "description": tool.get("description", ""),
                        "input_schema": tool.get("parameters") or {"type": "object", "properties": {}},
                    }
                    for tool in tools
                ]
            data = self._post(
                f"{self.base_url}/v1/messages",
                {
                    "x-api-key": self.api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                body,
            )
            content = data.get("content") or []
            text_parts = [block.get("text", "") for block in content if block.get("type") == "text"]
            calls: list[dict] = []
            for block in content:
                if block.get("type") == "tool_use":
                    calls.append({
                        "id": block.get("id", ""),
                        "name": block.get("name", ""),
                        "input": block.get("input") or {},
                    })
            messages.append({"role": "assistant", "content": content})
            return "\n".join(part for part in text_parts if part).strip(), calls

        # OpenAI-compatible (openai, openrouter, ollama, ...)
        body = {
            "model": self.model,
            "messages": messages,
        }
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool.get("description", ""),
                        "parameters": tool.get("parameters") or {"type": "object", "properties": {}},
                    },
                }
                for tool in tools
            ]
        data = self._post(
            f"{self.base_url}/chat/completions",
            {
                "Authorization": f"Bearer {self.api_key}",
                "content-type": "application/json",
            },
            body,
        )
        choices = data.get("choices") or []
        if not choices:
            raise LLMError(f"LLM returned no choices: {json.dumps(data)[:500]}")
        message = choices[0].get("message") or {}
        assistant: dict[str, Any] = {"role": "assistant", "content": message.get("content")}
        if message.get("tool_calls"):
            assistant["tool_calls"] = message["tool_calls"]
        messages.append(assistant)

        calls = []
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            raw_args = function.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except json.JSONDecodeError:
                args = {}
            calls.append({
                "id": call.get("id", ""),
                "name": function.get("name", ""),
                "input": args if isinstance(args, dict) else {},
            })
        return (message.get("content") or "").strip(), calls

    def add_user_text(self, messages: list[dict], text: str) -> None:
        """Añade un mensaje de usuario (por ejemplo, una indicación de continuación)."""
        if self.kind == "anthropic":
            messages.append({"role": "user", "content": [{"type": "text", "text": text}]})
        else:
            messages.append({"role": "user", "content": text})

    def add_tool_results(self, messages: list[dict], results: list[dict]) -> None:
        """Añade los resultados de herramientas al historial.

        results: lista de {"id", "name", "content", "is_error"}.
        """
        if self.kind == "anthropic":
            blocks = [
                {
                    "type": "tool_result",
                    "tool_use_id": item["id"],
                    "content": item["content"],
                    "is_error": bool(item.get("is_error")),
                }
                for item in results
            ]
            messages.append({"role": "user", "content": blocks})
            return
        for item in results:
            messages.append({
                "role": "tool",
                "tool_call_id": item["id"],
                "name": item.get("name", ""),
                "content": item["content"],
            })
