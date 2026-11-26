"""Model client for the OpenAI chat-completions API. Groq exposes the same API, so LLM_PROVIDER=groq just changes the
base URL, key and model (see core/config.py); the rest of the agent runtime is unchanged."""
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.core.config import get_settings


class LLMError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


@dataclass
class ToolCallRequest:
    id: str
    name: str
    arguments: str  # raw JSON string from the model


@dataclass
class AssistantTurn:
    content: str | None
    tool_calls: list[ToolCallRequest] = field(default_factory=list)


class LLMClient(Protocol):
    name: str

    def chat(self, messages: list[dict], tools: list[dict] | None, model: str, temperature: float) -> AssistantTurn: ...


class OpenAIClient:
    def __init__(self):
        from openai import OpenAI
        s = get_settings()
        groq = s.llm_provider == "groq"
        self.name = s.llm_provider
        self._label = "Groq" if groq else "OpenAI"
        self._model_override = s.groq_model if groq else None  # agents store OpenAI names; Groq needs its own id
        extra = {"base_url": s.groq_base_url} if groq else {}
        self._client = OpenAI(api_key=s.groq_api_key if groq else s.openai_api_key, timeout=s.openai_timeout_seconds,
                              max_retries=s.openai_max_retries, **extra)

    def chat(self, messages, tools, model, temperature) -> AssistantTurn:
        model = self._model_override or model
        kwargs: dict[str, Any] = {"model": model, "messages": messages, "temperature": temperature}
        if tools:
            kwargs["tools"] = [{"type": "function", "function": t} for t in tools]
        try:
            resp = self._client.chat.completions.create(**kwargs)
        except Exception as exc:  # map provider errors to user-safe messages; never leak internals
            kind = type(exc).__name__
            if kind == "AuthenticationError":
                raise LLMError("openai_auth", f"{self._label} rejected the configured API key.") from exc
            if kind == "RateLimitError":
                raise LLMError("openai_rate_limited", f"{self._label} rate limit or quota reached. Try again later.") from exc
            if kind in ("APITimeoutError", "Timeout"):
                raise LLMError("openai_timeout", "The model provider timed out.") from exc
            if kind == "APIConnectionError":
                raise LLMError("openai_unreachable", "Could not reach the model provider.") from exc
            if kind == "NotFoundError":
                raise LLMError("openai_model_not_found", f"Model '{model}' was not found for this API key.") from exc
            raise LLMError("openai_error", "The model provider returned an error.") from exc
        msg = resp.choices[0].message
        calls = [ToolCallRequest(c.id, c.function.name, c.function.arguments or "{}")
                 for c in (msg.tool_calls or [])]
        return AssistantTurn(content=msg.content, tool_calls=calls)


def make_llm() -> LLMClient:
    s = get_settings()
    if not s.openai_configured:
        raise LLMError("openai_not_configured", f"{s.llm_key_env} is not configured on the server.")
    return OpenAIClient()