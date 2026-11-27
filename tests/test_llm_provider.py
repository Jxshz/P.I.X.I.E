import json
from unittest.mock import AsyncMock, MagicMock, patch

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
