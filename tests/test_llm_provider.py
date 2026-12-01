import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import groq
import httpx
import pytest

from backend.agent.session_manager import SessionManager
from backend.llm import (
    LLMProvider,
    bind_shared_governance,
    get_groq_timeout,
    unbind_shared_governance,
)
from backend.storage.usage_store import UsageStore
from backend.tools.calendar_intelligence import (
    CombinedScheduleSummaryTool,
    RecommendTaskPrioritiesTool,
    SummarizeRemindersTool,
    SummarizeScheduleTool,
)
from backend.tools.calendar_planning import ProposeCalendarActionPlanTool
from backend.tools.email_intelligence import (
    ExtractEmailTasksTool,
    SummarizeEmailThreadTool,
    SummarizeEmailTool,
)
from backend.tools.execution import ActionExecutionError, ExecutionContext


def _make_completion(content_text="{}", prompt_tokens=12, total_tokens=40):
    msg = MagicMock()
    msg.content = content_text
    msg.tool_calls = None
    comp = MagicMock()
    comp.choices = [MagicMock(message=msg)]
    comp.usage = MagicMock(prompt_tokens=prompt_tokens, total_tokens=total_tokens)
    return comp


def test_timeout_env_parsing(monkeypatch):
    monkeypatch.delenv("GROQ_TIMEOUT_SECONDS", raising=False)
    assert get_groq_timeout() == 30.0

    monkeypatch.setenv("GROQ_TIMEOUT_SECONDS", "12.5")
    assert get_groq_timeout() == 12.5

    monkeypatch.setenv("GROQ_TIMEOUT_SECONDS", "-5")
    assert get_groq_timeout() == 30.0

    monkeypatch.setenv("GROQ_TIMEOUT_SECONDS", "invalid")
    assert get_groq_timeout() == 30.0


@pytest.mark.asyncio
async def test_async_provider_retries_transient_error_and_commits_usage(tmp_path):
    from backend.agent.token_governor import TokenGovernor

    gov = TokenGovernor()
    store = UsageStore(db_path=str(tmp_path / "usage.db"))
    try:
        provider = LLMProvider(
            governor=gov,
            usage_store=store,
            timeout=5.0,
            max_retries=2,
            retry_base_delay=0.0,
        )
        client = MagicMock()
        client.chat.completions.create = AsyncMock(
            side_effect=[
                ConnectionError("transient reset"),
                _make_completion("Recovered", prompt_tokens=20, total_tokens=55),
            ]
        )

        comp = await provider.achat_completion(
            messages=[{"role": "user", "content": "Hello"}],
            client=client,
        )
        assert comp.choices[0].message.content == "Recovered"
        assert client.chat.completions.create.call_count == 2

        status = gov.get_status()
        assert status["requests_minute"] == 1
        assert status["tokens_minute"] == 55
        hist = store.get_daily_history(days=1)["days"]
        assert hist[0]["requests"] == 1
        assert hist[0]["tokens"] == 55
    finally:
        store.close()


@pytest.mark.asyncio
async def test_async_provider_does_not_retry_non_transient_and_rolls_back(tmp_path):
    from backend.agent.token_governor import TokenGovernor

    gov = TokenGovernor()
    store = UsageStore(db_path=str(tmp_path / "usage.db"))
    try:
        provider = LLMProvider(
            governor=gov,
            usage_store=store,
            timeout=5.0,
            max_retries=2,
            retry_base_delay=0.0,
        )
        client = MagicMock()
        client.chat.completions.create = AsyncMock(
            side_effect=ValueError("Bad payload")
        )

        with pytest.raises(ValueError, match="Bad payload"):
            await provider.achat_completion(
                messages=[{"role": "user", "content": "Hello"}],
                client=client,
            )

        assert client.chat.completions.create.call_count == 1
        status = gov.get_status()
        assert status["requests_minute"] == 0
        assert status["tokens_minute"] == 0
    finally:
        store.close()


def test_sync_provider_timeout_and_retry_exhaustion_rolls_back(tmp_path):
    from backend.agent.token_governor import TokenGovernor

    gov = TokenGovernor()
    store = UsageStore(db_path=str(tmp_path / "usage.db"))
    try:
        provider = LLMProvider(
            governor=gov,
            usage_store=store,
            timeout=7.5,
            max_retries=1,
            retry_base_delay=0.0,
        )
        mock_factory = MagicMock()
        mock_client = MagicMock()
        mock_client.chat.completions.create.side_effect = TimeoutError("socket timeout")
        mock_factory.return_value = mock_client

        with pytest.raises(TimeoutError):
            provider.chat_json(
                system_prompt="SYS",
                user_content="DATA",
                client_factory=mock_factory,
            )

        mock_factory.assert_called_with(timeout=7.5)
        assert mock_client.chat.completions.create.call_count == 2
        assert gov.get_status()["requests_minute"] == 0
        assert gov.get_status()["tokens_minute"] == 0
    finally:
        store.close()


def test_intelligence_tools_share_governor_and_usage_store(tmp_path):
    mgr = SessionManager(db_path=str(tmp_path / "sessions.db"))
    bind_shared_governance(mgr.governor, mgr.usage_store)
    ctx = ExecutionContext(tool_call_id="tool-1", is_confirmed=False)
    try:
        mgr.governor.rpm_limit = 8
        mgr.governor.rpd_limit = 8

        with (
            patch("backend.tools.email_intelligence.Groq") as email_groq,
            patch("backend.tools.calendar_intelligence.Groq") as cal_groq,
        ):

            def make_client(payload: dict):
                c = MagicMock()
                c.chat.completions.create.return_value = _make_completion(
                    json.dumps(payload), prompt_tokens=10, total_tokens=25
                )
                return c

            email_groq.side_effect = [
                make_client({"summary": "S1", "key_points": ["P1"]}),
                make_client(
                    {"summary": "T1", "unresolved_issues": [], "decisions": []}
                ),
                make_client({"tasks": []}),
            ]
            cal_groq.side_effect = [
                make_client(
                    {
                        "summary": "Sched",
                        "event_count": 0,
                        "earliest_event": None,
                        "latest_event": None,
                        "free_gaps": [],
                        "busy_periods": [],
                    }
                ),
                make_client(
                    {
                        "summary": "Rem",
                        "total_reminders": 0,
                        "completed_reminders": 0,
                        "incomplete_reminders": 0,
                        "overdue_reminders": [],
                        "upcoming_reminders": [],
                    }
                ),
                make_client({"summary": "Comb", "key_focus_areas": []}),
                make_client({"recommendations": []}),
                make_client({"plan_id": "p1", "status": "valid", "steps": []}),
            ]

            SummarizeEmailTool().execute(ctx, email_content="Hello")
            SummarizeEmailThreadTool().execute(ctx, thread_messages=["Msg 1"])
            ExtractEmailTasksTool().execute(ctx, email_content="Task 1")
            SummarizeScheduleTool().execute(ctx, events_json="[]")
            SummarizeRemindersTool().execute(ctx, reminders_json="[]")
            CombinedScheduleSummaryTool().execute(
                ctx, events_json="[]", reminders_json="[]"
            )
            RecommendTaskPrioritiesTool().execute(ctx, reminders_json="[]")
            ProposeCalendarActionPlanTool().execute(
                ctx, intent="Plan", events_json="[]", reminders_json="[]"
            )

        status = mgr.governor.get_status()
        assert status["requests_minute"] == 8
        assert status["tokens_minute"] == 200  # 8 * 25 tokens
        assert status["requests_day"] == 8
        assert status["tokens_day"] == 200

        days = mgr.usage_store.get_daily_history(days=1)["days"]
        assert days[0]["requests"] == 8
        assert days[0]["tokens"] == 200

        # Next call exceeds shared RPM=8 limit -> blocked & logged as rate limit
        with pytest.raises(ActionExecutionError) as exc:
            SummarizeEmailTool().execute(ctx, email_content="Blocked")
        assert exc.value.code == "rate_limit_exceeded"
        assert (
            mgr.usage_store.get_daily_history(days=1)["days"][0]["rate_limit_blocks"]
            == 1
        )
    finally:
        unbind_shared_governance(mgr.governor, mgr.usage_store)
        mgr.close()


def _make_bad_request_error(
    code: str = "tool_use_failed",
    message: str = "Failed to call a function. Please adjust your prompt.",
    failed_generation: str = '<function=grab_file>{"path": "DCIM/Camera", "latest": "true"}</function>',
) -> groq.BadRequestError:
    payload = {
        "error": {
            "message": message,
            "type": "invalid_request_error",
            "code": code,
            "failed_generation": failed_generation,
        }
    }
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    resp = httpx.Response(400, request=req, json=payload)
    return groq.BadRequestError("Error code: 400", response=resp, body=payload)


@pytest.mark.asyncio
async def test_provider_logs_full_groq_400_body(tmp_path, caplog):
    from backend.agent.token_governor import TokenGovernor

    gov = TokenGovernor()
    store = UsageStore(db_path=str(tmp_path / "usage.db"))
    try:
        provider = LLMProvider(
            governor=gov,
            usage_store=store,
            model="openai/gpt-oss-120b",
            timeout=5.0,
            max_retries=1,
            retry_base_delay=0.0,
        )
        client = MagicMock()
        bad_err = _make_bad_request_error()
        client.chat.completions.create = AsyncMock(side_effect=bad_err)

        with caplog.at_level(logging.ERROR, logger="backend.llm.provider"):
            with pytest.raises(groq.BadRequestError):
                await provider.achat_completion(
                    messages=[{"role": "user", "content": "Grab latest photo"}],
                    client=client,
                )

        assert client.chat.completions.create.call_count == 1
        assert gov.get_status()["requests_minute"] == 0
        assert "tool_use_failed" in caplog.text
        assert "Failed to call a function." in caplog.text
        assert "failed_generation" in caplog.text
        assert "<function=grab_file>" in caplog.text
    finally:
        store.close()


@pytest.mark.asyncio
async def test_agent_auto_recovers_once_from_tool_use_failed(
    tmp_path, monkeypatch, caplog
):
    from backend.agent.core import AgentCore

    monkeypatch.setenv("PIXIE_ALLOWED_FS_ROOT", str(tmp_path))
    monkeypatch.delenv("PIXIE_PASSCODE_HASH", raising=False)
    monkeypatch.delenv("PIXIE_PASSCODE", raising=False)
    cam = tmp_path / "DCIM" / "Camera"
    cam.mkdir(parents=True)
    (cam / "IMG_999.jpg").write_bytes(b"\x89PNG\r\n\x1a\n")

    agent = AgentCore(enable_memory=False)
    agent.model = "openai/gpt-oss-120b"
    agent.governor.tpm_limit = 100000

    tc = MagicMock()
    tc.id = "tc-recover-1"
    tc.function = MagicMock()
    tc.function.name = "grab_file"
    tc.function.arguments = json.dumps(
        {"path": "DCIM/Camera", "latest": "true", "pattern": "photo"}
    )

    tool_comp = MagicMock()
    tool_msg = MagicMock()
    tool_msg.content = None
    tool_msg.tool_calls = [tc]
    tool_comp.choices = [MagicMock(message=tool_msg)]
    tool_comp.usage = MagicMock(prompt_tokens=20, total_tokens=45)

    final_comp = _make_completion("Grabbed IMG_999.jpg.", prompt_tokens=25, total_tokens=40)

    agent.client.chat.completions.create = AsyncMock(
        side_effect=[_make_bad_request_error(), tool_comp, final_comp]
    )

    with caplog.at_level(logging.ERROR, logger="backend.llm.provider"):
        disp, spoken, action = await agent.process_intent(
            "Grab the latest photo from DCIM/Camera"
        )

    assert action is None
    assert "IMG_999.jpg" in disp
    assert "400" not in disp
    assert agent.client.chat.completions.create.call_count == 3

    retry_call_kwargs = agent.client.chat.completions.create.call_args_list[1].kwargs
    assert retry_call_kwargs["model"] == "llama-3.3-70b-versatile"
    assert retry_call_kwargs["temperature"] == 0.0
    assert any(
        "tool_use_failed" in str(m.get("content", ""))
        for m in retry_call_kwargs["messages"]
    )
    # Retry formatting instruction is transient and not persisted to conversation_history
    assert not any(
        "tool_use_failed" in str(m.get("content", ""))
        for m in agent.conversation_history
    )
    attachments = agent.pop_turn_attachments()
    assert len(attachments) == 1
    assert attachments[0]["filename"] == "IMG_999.jpg"
    assert "tool_use_failed" in caplog.text

    # When retry ALSO fails with 400, do not loop infinitely and sanitize safely
    agent2 = AgentCore(enable_memory=False)
    agent2.model = "openai/gpt-oss-120b"
    agent2.client.chat.completions.create = AsyncMock(
        side_effect=[_make_bad_request_error(), _make_bad_request_error()]
    )
    disp2, _, _ = await agent2.process_intent("Grab the latest photo")
    assert agent2.client.chat.completions.create.call_count == 2
    assert disp2 == "Error connecting to Groq API: AI provider returned an error (status 400)."


def _make_rate_limit_error(
    status_code: int = 429,
    code: str = "rate_limit_exceeded",
    message: str = (
        "Rate limit reached for model openai/gpt-oss-120b on tokens per minute (TPM): "
        "Limit 8000, Requested 8450, Used 0."
    ),
) -> Exception:
    payload = {
        "error": {
            "message": message,
            "type": "tokens",
            "code": code,
        }
    }
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    resp = httpx.Response(status_code, request=req, json=payload, headers={"Retry-After": "12"})
    if status_code == 429:
        return groq.RateLimitError("Error code: 429", response=resp, body=payload)
    return groq.APIStatusError(f"Error code: {status_code}", response=resp, body=payload)


@pytest.mark.asyncio
async def test_provider_auto_falls_back_on_groq_429_and_tpm_errors(tmp_path):
    from backend.agent.token_governor import TokenGovernor
    from backend.llm import ProviderRateLimitError

    gov = TokenGovernor()
    store = UsageStore(db_path=str(tmp_path / "usage.db"))
    try:
        provider = LLMProvider(
            governor=gov,
            usage_store=store,
            model="openai/gpt-oss-120b",
            timeout=5.0,
            max_retries=1,
            retry_base_delay=0.0,
        )
        client = MagicMock()
        client.chat.completions.create = AsyncMock(
            side_effect=[
                _make_rate_limit_error(status_code=429),
                _make_completion("Fallback succeeded", prompt_tokens=30, total_tokens=70),
            ]
        )

        comp = await provider.achat_completion(
            messages=[{"role": "user", "content": "Hello"}],
            client=client,
        )
        assert comp.choices[0].message.content == "Fallback succeeded"
        assert client.chat.completions.create.call_count == 2
        assert client.chat.completions.create.call_args_list[0].kwargs["model"] == "openai/gpt-oss-120b"
        assert client.chat.completions.create.call_args_list[1].kwargs["model"] == "llama-3.3-70b-versatile"
        assert gov.get_status()["governor_status"] == "OPTIMAL"
        assert store.get_daily_history(days=1)["days"][0]["rate_limit_blocks"] == 0

        # HTTP 413 TPM single-turn limit error also falls back immediately
        client.chat.completions.create = AsyncMock(
            side_effect=[
                _make_rate_limit_error(status_code=413),
                _make_completion("Recovered from 413 TPM", prompt_tokens=20, total_tokens=50),
            ]
        )
        comp2 = await provider.achat_completion(
            messages=[{"role": "user", "content": "Grab photo"}],
            client=client,
        )
        assert comp2.choices[0].message.content == "Recovered from 413 TPM"
        assert client.chat.completions.create.call_args_list[1].kwargs["model"] == "llama-3.3-70b-versatile"

        # When BOTH primary and fallback return 429, raise ProviderRateLimitError
        client.chat.completions.create = AsyncMock(
            side_effect=[
                _make_rate_limit_error(status_code=429),
                _make_rate_limit_error(status_code=429),
            ]
        )
        with pytest.raises(ProviderRateLimitError) as exc_info:
            await provider.achat_completion(
                messages=[{"role": "user", "content": "Still limited"}],
                client=client,
            )
        assert exc_info.value.fallback_attempted is True
        assert exc_info.value.retry_after == 12
        assert client.chat.completions.create.call_count == 2
    finally:
        store.close()


@pytest.mark.asyncio
async def test_agent_retries_with_fallback_model_on_429_before_rate_limit_error(
    tmp_path, monkeypatch
):
    from backend.agent.core import AgentCore

    monkeypatch.setenv("PIXIE_ALLOWED_FS_ROOT", str(tmp_path))
    monkeypatch.delenv("PIXIE_PASSCODE_HASH", raising=False)
    monkeypatch.delenv("PIXIE_PASSCODE", raising=False)
    cam = tmp_path / "DCIM" / "Camera"
    cam.mkdir(parents=True)
    (cam / "IMG_777.jpg").write_bytes(b"\x89PNG\r\n\x1a\n")

    agent = AgentCore(enable_memory=False)
    agent.model = "openai/gpt-oss-120b"
    agent.governor.tpm_limit = 8000

    tc = MagicMock()
    tc.id = "tc-tpm-1"
    tc.function = MagicMock()
    tc.function.name = "grab_file"
    tc.function.arguments = json.dumps({"path": "DCIM/Camera", "latest": True})

    tool_comp = MagicMock()
    tool_msg = MagicMock()
    tool_msg.content = None
    tool_msg.tool_calls = [tc]
    tool_comp.choices = [MagicMock(message=tool_msg)]
    tool_comp.usage = MagicMock(prompt_tokens=3000, total_tokens=3500)

    final_comp = _make_completion("Grabbed IMG_777.jpg.", prompt_tokens=3100, total_tokens=3400)

    agent.client.chat.completions.create = AsyncMock(
        side_effect=[
            _make_rate_limit_error(status_code=429),
            tool_comp,
            _make_rate_limit_error(status_code=429),
            final_comp,
        ]
    )

    disp, _, action = await agent.process_intent("Grab the latest photo from DCIM/Camera")
    assert action is None
    assert "IMG_777.jpg" in disp
    assert "short-term processing limit" not in disp.lower()
    assert agent.client.chat.completions.create.call_count == 4
    assert agent.client.chat.completions.create.call_args_list[0].kwargs["model"] == "openai/gpt-oss-120b"
    assert agent.client.chat.completions.create.call_args_list[1].kwargs["model"] == "llama-3.3-70b-versatile"
    assert agent.client.chat.completions.create.call_args_list[2].kwargs["model"] == "openai/gpt-oss-120b"
    assert agent.client.chat.completions.create.call_args_list[3].kwargs["model"] == "llama-3.3-70b-versatile"
    assert agent.governor.get_status()["governor_status"] == "OPTIMAL"
