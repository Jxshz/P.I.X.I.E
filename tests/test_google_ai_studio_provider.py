import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import backend.main as main_module
from backend.agent.core import AgentCore
from backend.agent.session_manager import SessionManager
from backend.agent.token_governor import TokenGovernor
from backend.llm import (
    PROVIDER_GOOGLE_AI_STUDIO,
    PROVIDER_GROQ,
    LLMProvider,
    build_chat_completions_url,
    build_route_chain,
    strip_reasoning_blocks,
)
from backend.storage.session_store import SessionStore
from backend.storage.usage_store import UsageStore


def _openai_json_response(
    content: str = "Hello from Google AI Studio",
    model: str = "gemma-4-31b-it",
    prompt_tokens: int = 15,
    total_tokens: int = 35,
    tool_calls: list[dict] | None = None,
) -> dict:
    msg: dict = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {
        "id": "chatcmpl-test-123",
        "model": model,
        "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": total_tokens - prompt_tokens,
            "total_tokens": total_tokens,
        },
    }


def _make_mock_async_http_client(handler):
    transport = httpx.MockTransport(handler)
    orig_async_client = httpx.AsyncClient

    def _factory(*args, **kwargs):
        kwargs["transport"] = transport
        return orig_async_client(*args, **kwargs)

    return _factory


def _make_mock_sync_http_client(handler):
    transport = httpx.MockTransport(handler)
    orig_client = httpx.Client

    def _factory(*args, **kwargs):
        kwargs["transport"] = transport
        return orig_client(*args, **kwargs)

    return _factory


def test_build_chat_completions_url_never_duplicates():
    assert (
        build_chat_completions_url(
            "https://generativelanguage.googleapis.com/v1beta/openai/"
        )
        == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    )
    assert (
        build_chat_completions_url(
            "https://generativelanguage.googleapis.com/v1beta/openai"
        )
        == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    )
    assert (
        build_chat_completions_url(
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        )
        == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    )


@pytest.mark.asyncio
async def test_gemini_api_key_routes_to_google_ai_studio_with_gemma_primary(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.delenv("GOOGLE_AI_STUDIO_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("PIXIE_PRIMARY_MODEL", raising=False)

    captured_requests: list[tuple[str, dict, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append((str(request.url), dict(request.headers), body))
        return httpx.Response(
            200,
            json=_openai_json_response("Operational, Sir.", model=body["model"]),
        )

    gov = TokenGovernor()
    store = UsageStore(db_path=str(tmp_path / "usage.db"))
    try:
        provider = LLMProvider(governor=gov, usage_store=store, timeout=5.0)
        with patch(
            "backend.llm.provider.httpx.AsyncClient",
            side_effect=_make_mock_async_http_client(handler),
        ):
            comp = await provider.achat_completion(
                messages=[{"role": "user", "content": "Status report"}],
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": "ping",
                            "description": "Ping",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
                temperature=0.3,
                max_tokens=512,
            )

        assert comp.choices[0].message.content == "Operational, Sir."
        assert len(captured_requests) == 1
        url, headers, payload = captured_requests[0]
        assert (
            url
            == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        )
        assert headers["authorization"] == "Bearer test-gemini-key"
        assert payload["model"] == "gemma-4-31b-it"
        assert payload["max_tokens"] == 512
        assert payload["temperature"] == 0.3
        assert payload["tool_choice"] == "auto"
        assert len(payload["tools"]) == 1
        assert "max_completion_tokens" not in payload

        routing = provider.get_routing_status()
        assert routing["active_provider"] == PROVIDER_GOOGLE_AI_STUDIO
        assert routing["active_model"] == "gemma-4-31b-it"
        assert routing["fallback_model"] == "gemma-4-26b-it"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_google_ai_studio_alias_and_primary_model_override(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_AI_STUDIO_KEY", "alias-gemini-key")
    monkeypatch.setenv("PIXIE_PRIMARY_MODEL", "gemma-4-custom-it")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)

    seen_models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_models.append(body["model"])
        return httpx.Response(200, json=_openai_json_response(model=body["model"]))

    gov = TokenGovernor()
    store = UsageStore(db_path=str(tmp_path / "usage.db"))
    try:
        provider = LLMProvider(governor=gov, usage_store=store)
        with patch(
            "backend.llm.provider.httpx.AsyncClient",
            side_effect=_make_mock_async_http_client(handler),
        ):
            await provider.achat_completion(
                messages=[{"role": "user", "content": "Hi"}]
            )
        assert seen_models == ["gemma-4-custom-it"]
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_status", [429, 404, 500, 502, 503, 504])
async def test_fallback_chain_on_429_404_and_5xx(
    tmp_path, monkeypatch, failure_status
):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("PIXIE_PRIMARY_MODEL", raising=False)

    attempted_models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        model = body["model"]
        attempted_models.append(model)
        if model in ("gemma-4-31b-it", "gemma-4-26b-it"):
            return httpx.Response(
                failure_status,
                json={"error": {"message": f"Simulated {failure_status}"}},
            )
        return httpx.Response(
            200,
            json=_openai_json_response("Recovered on flash-lite", model=model),
        )

    gov = TokenGovernor()
    store = UsageStore(db_path=str(tmp_path / "usage.db"))
    try:
        provider = LLMProvider(
            governor=gov,
            usage_store=store,
            timeout=5.0,
            max_retries=1,
            retry_base_delay=0.0,
        )
        with patch(
            "backend.llm.provider.httpx.AsyncClient",
            side_effect=_make_mock_async_http_client(handler),
        ):
            comp = await provider.achat_completion(
                messages=[{"role": "user", "content": "Hello"}]
            )

        assert comp.choices[0].message.content == "Recovered on flash-lite"
        assert attempted_models == [
            "gemma-4-31b-it",
            "gemma-4-26b-it",
            "gemini-3.5-flash-lite",
        ]
        routing = provider.get_routing_status()
        assert routing["active_provider"] == PROVIDER_GOOGLE_AI_STUDIO
        assert routing["active_model"] == "gemini-3.5-flash-lite"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_fallback_chain_on_connection_timeout_and_optional_groq(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.delenv("GROQ_MODEL", raising=False)
    monkeypatch.delenv("PIXIE_PRIMARY_MODEL", raising=False)

    google_attempts: list[str] = []

    def google_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        google_attempts.append(body["model"])
        if body["model"] == "gemma-4-31b-it":
            raise httpx.ReadTimeout("Google read timeout", request=request)
        return httpx.Response(
            404, json={"error": {"message": "Model unavailable"}}
        )

    groq_comp = MagicMock()
    groq_msg = MagicMock()
    groq_msg.content = "Recovered via Groq"
    groq_msg.tool_calls = None
    groq_comp.choices = [MagicMock(message=groq_msg)]
    groq_comp.usage = MagicMock(prompt_tokens=10, total_tokens=25)

    mock_groq_client = MagicMock()
    mock_groq_client.chat.completions.create = AsyncMock(return_value=groq_comp)

    gov = TokenGovernor()
    store = UsageStore(db_path=str(tmp_path / "usage.db"))
    try:
        provider = LLMProvider(
            governor=gov,
            usage_store=store,
            timeout=5.0,
            max_retries=1,
            retry_base_delay=0.0,
            async_client=mock_groq_client,
        )
        with patch(
            "backend.llm.provider.httpx.AsyncClient",
            side_effect=_make_mock_async_http_client(google_handler),
        ):
            comp = await provider.achat_completion(
                messages=[{"role": "user", "content": "Hello"}]
            )

        assert comp.choices[0].message.content == "Recovered via Groq"
        assert google_attempts == [
            "gemma-4-31b-it",
            "gemma-4-26b-it",
            "gemini-3.5-flash-lite",
        ]
        assert mock_groq_client.chat.completions.create.call_count == 1
        assert (
            mock_groq_client.chat.completions.create.call_args.kwargs["model"]
            == "llama-3.3-70b-versatile"
        )
        routing = provider.get_routing_status()
        assert routing["active_provider"] == PROVIDER_GROQ
        assert routing["active_model"] == "llama-3.3-70b-versatile"
    finally:
        store.close()


def test_sync_chat_json_strips_unsupported_response_format_and_falls_back(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("PIXIE_PRIMARY_MODEL", raising=False)

    seen_calls: list[tuple[str, bool]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        has_rf = "response_format" in body
        seen_calls.append((body["model"], has_rf))
        if body["model"] == "gemma-4-31b-it" and has_rf:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "JSON mode / response_format is not supported for this model"
                    }
                },
            )
        return httpx.Response(
            200,
            json=_openai_json_response('{"summary": "OK"}', model=body["model"]),
        )

    gov = TokenGovernor()
    store = UsageStore(db_path=str(tmp_path / "usage.db"))
    try:
        provider = LLMProvider(governor=gov, usage_store=store, timeout=5.0)
        with patch(
            "backend.llm.provider.httpx.Client",
            side_effect=_make_mock_sync_http_client(handler),
        ):
            parsed = provider.chat_json(
                system_prompt="Return JSON",
                user_content="Test",
            )
        assert parsed == {"summary": "OK"}
        assert seen_calls == [
            ("gemma-4-31b-it", True),
            ("gemma-4-31b-it", False),
        ]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_backward_compatibility_when_only_groq_api_key_is_set(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_AI_STUDIO_KEY", raising=False)
    monkeypatch.delenv("PIXIE_PRIMARY_MODEL", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-only")
    monkeypatch.setenv("GROQ_MODEL", "llama-3.3-70b-versatile")

    routes = build_route_chain()
    assert routes == [
        (PROVIDER_GROQ, "llama-3.3-70b-versatile"),
        (PROVIDER_GROQ, "llama-3.1-8b-instant"),
    ]

    mock_client = MagicMock()
    comp_msg = MagicMock()
    comp_msg.content = "Groq reply"
    comp_msg.tool_calls = None
    comp = MagicMock()
    comp.choices = [MagicMock(message=comp_msg)]
    comp.usage = MagicMock(prompt_tokens=8, total_tokens=20)
    mock_client.chat.completions.create = AsyncMock(return_value=comp)

    gov = TokenGovernor()
    store = UsageStore(db_path=str(tmp_path / "usage.db"))
    try:
        provider = LLMProvider(governor=gov, usage_store=store, async_client=mock_client)
        res = await provider.achat_completion(
            messages=[{"role": "user", "content": "Hello"}]
        )
        assert res.choices[0].message.content == "Groq reply"
        routing = provider.get_routing_status()
        assert routing["active_provider"] == PROVIDER_GROQ
        assert routing["active_model"] == "llama-3.3-70b-versatile"
        assert routing["fallback_model"] == "llama-3.1-8b-instant"
    finally:
        store.close()


def test_usage_telemetry_reports_google_ai_studio_provider_and_models(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("PIXIE_PRIMARY_MODEL", raising=False)

    store = SessionStore(str(tmp_path / "sessions.db"))
    mgr = SessionManager(session_store=store)
    try:
        with patch("backend.main.session_manager", mgr):
            with TestClient(main_module.app) as client:
                usage = client.get("/api/usage").json()
                status = client.get("/api/status").json()

        for payload in (usage, status):
            assert payload["active_provider"] == PROVIDER_GOOGLE_AI_STUDIO
            assert payload["provider"] == PROVIDER_GOOGLE_AI_STUDIO
            assert payload["active_model"] == "gemma-4-31b-it"
            assert payload["model"] == "gemma-4-31b-it"
            assert payload["fallback_model"] == "gemma-4-26b-it"
            assert payload["fallback_models"] == [
                "gemma-4-26b-it",
                "gemini-3.5-flash-lite",
            ]
    finally:
        mgr.close()


@pytest.mark.asyncio
async def test_agent_core_works_with_gemini_key_only(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("PIXIE_PRIMARY_MODEL", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json=_openai_json_response("All systems nominal, Sir.", model=body["model"]),
        )

    agent = AgentCore(enable_memory=False)
    assert agent.client is None
    assert agent.model == "gemma-4-31b-it"

    with patch(
        "backend.llm.provider.httpx.AsyncClient",
        side_effect=_make_mock_async_http_client(handler),
    ):
        disp, spoken, action = await agent.process_intent("Status check")

    assert action is None
    assert "All systems nominal, Sir." in disp
    assert spoken


def test_strip_reasoning_blocks_removes_thought_and_channel_markers():
    assert (
        strip_reasoning_blocks(
            "<thought>Plan: greet user.\nStep 2.</thought>\n\nGood afternoon, Sir."
        )
        == "Good afternoon, Sir."
    )
    assert (
        strip_reasoning_blocks(
            "<|channel>thought\nLet me verify...\n<channel|>All systems are ready."
        )
        == "All systems are ready."
    )
    assert (
        strip_reasoning_blocks("Final answer.<thought>unclosed trailing thought")
        == "Final answer."
    )
    assert strip_reasoning_blocks("<thought>only internal thinking") == ""


@pytest.mark.asyncio
async def test_achat_completion_strips_thought_and_sends_minimal_reasoning_effort(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("PIXIE_PRIMARY_MODEL", raising=False)

    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        if "reasoning_effort" in body and len(seen_payloads) == 1:
            return httpx.Response(
                400,
                json={"error": {"message": "Unknown name 'reasoning_effort'"}},
            )
        return httpx.Response(
            200,
            json=_openai_json_response(
                "<thought>Thinking silently...\nChecking facts.</thought>\nHello, Sir!",
                model=body["model"],
            ),
        )

    gov = TokenGovernor()
    store = UsageStore(db_path=str(tmp_path / "usage.db"))
    try:
        provider = LLMProvider(governor=gov, usage_store=store, timeout=5.0)
        with patch(
            "backend.llm.provider.httpx.AsyncClient",
            side_effect=_make_mock_async_http_client(handler),
        ):
            comp = await provider.achat_completion(
                messages=[{"role": "user", "content": "Say hello"}]
            )

        assert seen_payloads[0]["reasoning_effort"] == "minimal"
        assert "reasoning_effort" not in seen_payloads[1]
        assert comp.choices[0].message.content == "Hello, Sir!"
    finally:
        store.close()


def test_chat_json_strips_thought_tags_before_parsing(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("PIXIE_PRIMARY_MODEL", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json=_openai_json_response(
                '<|channel>thought\nFormatting JSON.<channel|>\n<thought>ok</thought>{"status": "ok", "count": 2}',
                model=body["model"],
            ),
        )

    gov = TokenGovernor()
    store = UsageStore(db_path=str(tmp_path / "usage.db"))
    try:
        provider = LLMProvider(governor=gov, usage_store=store, timeout=5.0)
        with patch(
            "backend.llm.provider.httpx.Client",
            side_effect=_make_mock_sync_http_client(handler),
        ):
            parsed = provider.chat_json(
                system_prompt="Return JSON",
                user_content="Summarize",
            )
        assert parsed == {"status": "ok", "count": 2}
    finally:
        store.close()


@pytest.mark.asyncio
async def test_agent_core_strips_thought_tags_from_reply_and_persisted_history(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("PIXIE_PRIMARY_MODEL", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json=_openai_json_response(
                "<thought>Internal chain of thought that must stay hidden.</thought>\n"
                "Your schedule is clear this afternoon, Sir.",
                model=body["model"],
            ),
        )

    session_store = SessionStore(str(tmp_path / "sessions.db"))
    agent = AgentCore(session_store=session_store, enable_memory=False)
    try:
        with patch(
            "backend.llm.provider.httpx.AsyncClient",
            side_effect=_make_mock_async_http_client(handler),
        ):
            disp, spoken, action = await agent.process_intent("Check my afternoon")

        assert action is None
        assert "Internal chain of thought" not in disp
        assert "Internal chain of thought" not in spoken
        assert "<thought>" not in disp
        assert "<thought>" not in spoken
        assert "Your schedule is clear this afternoon, Sir." in disp
        assert "Your schedule is clear this afternoon" in spoken

        persisted = session_store.get_messages(agent.session_id)
        assistant_msgs = [m for m in persisted if m["role"] == "assistant"]
        assert len(assistant_msgs) == 1
        assert "<thought>" not in assistant_msgs[0]["content"]
        assert "Internal chain of thought" not in assistant_msgs[0]["content"]
        assert (
            assistant_msgs[0]["content"]
            == "Your schedule is clear this afternoon, Sir."
        )
    finally:
        session_store.close()
