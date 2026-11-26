"""LLM_PROVIDER switch: OpenAI (default) vs Groq (OpenAI-compatible, used only for cheap testing). No network calls."""
import openai
import pytest

from app.agents import llm as llm_mod
from app.agents.llm import LLMError, make_llm
from app.core.config import get_settings


class FakeOpenAI:
    instances: list["FakeOpenAI"] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.calls: list[dict] = []
        FakeOpenAI.instances.append(self)
        outer = self

        class _Completions:
            def create(self, **kw):
                outer.calls.append(kw)
                msg = type("M", (), {"content": "hi", "tool_calls": None})()
                return type("R", (), {"choices": [type("C", (), {"message": msg})()]})()

        self.chat = type("Chat", (), {"completions": _Completions()})()


@pytest.fixture(autouse=True)
def fake_sdk(monkeypatch):
    FakeOpenAI.instances.clear()
    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)


def test_default_provider_is_openai_and_uses_the_agent_model(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "openai_api_key", "sk-test")
    monkeypatch.setattr(s, "groq_api_key", "gsk-test")
    assert s.llm_provider == "openai" and s.openai_configured and s.llm_key_env == "OPENAI_API_KEY"
    client = make_llm()
    client.chat([{"role": "user", "content": "x"}], None, "gpt-4o-mini", 0.2)
    fake = FakeOpenAI.instances[0]
    assert client.name == "openai" and fake.kwargs["api_key"] == "sk-test" and "base_url" not in fake.kwargs
    assert fake.calls[0]["model"] == "gpt-4o-mini"


def test_groq_provider_uses_groq_key_base_url_and_model_override(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "llm_provider", "groq")
    monkeypatch.setattr(s, "groq_api_key", "gsk-test")
    monkeypatch.setattr(s, "openai_api_key", None)
    assert s.openai_configured and s.llm_key_env == "GROQ_API_KEY"
    client = make_llm()
    client.chat([{"role": "user", "content": "x"}], [{"name": "t", "parameters": {}}], "gpt-4o-mini", 0.2)
    fake = FakeOpenAI.instances[0]
    assert client.name == "groq"
    assert fake.kwargs["api_key"] == "gsk-test" and fake.kwargs["base_url"] == "https://api.groq.com/openai/v1"
    assert fake.calls[0]["model"] == "openai/gpt-oss-120b"       # agent's gpt-4o-mini is ignored under groq
    assert fake.calls[0]["tools"][0]["type"] == "function"


def test_groq_without_key_reports_the_right_variable(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "llm_provider", "groq")
    monkeypatch.setattr(s, "groq_api_key", None)
    monkeypatch.setattr(s, "openai_api_key", "sk-present-but-irrelevant")
    assert not s.openai_configured
    with pytest.raises(LLMError) as e:
        make_llm()
    assert "GROQ_API_KEY" in e.value.message and e.value.code == "openai_not_configured"


def test_switching_back_to_openai_needs_only_the_env_flag(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "openai_api_key", "sk-test")
    monkeypatch.setattr(s, "groq_api_key", "gsk-test")
    monkeypatch.setattr(s, "llm_provider", "groq")
    assert make_llm().name == "groq"
    monkeypatch.setattr(s, "llm_provider", "openai")
    assert make_llm().name == "openai" and llm_mod.OpenAIClient is not None


def test_provider_errors_name_the_active_provider(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "llm_provider", "groq")
    monkeypatch.setattr(s, "groq_api_key", "gsk-test")

    class RateLimitError(Exception):
        pass

    def boom(**kw):
        raise RateLimitError("429")

    client = make_llm()
    client._client.chat.completions.create = boom
    with pytest.raises(LLMError) as e:
        client.chat([], None, "m", 0.0)
    assert e.value.code == "openai_rate_limited" and "Groq" in e.value.message