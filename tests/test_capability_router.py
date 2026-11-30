import json
import os
from unittest.mock import patch

import pytest

from backend.agent.capability_router import CapabilityRouter


def test_empty_conversation():
    router = CapabilityRouter()
    caps = router.route([])
    assert caps == {"system", "orchestration"}


def test_purely_conversational_no_tools():
    router = CapabilityRouter()
    history = [{"role": "user", "content": "Hello! How are you today?"}]
    caps = router.route(history)
    # Should not trigger any capabilities
    assert caps == set()


def test_strict_domain_queries():
    router = CapabilityRouter()

    # Calendar
    history = [{"role": "user", "content": "What events do I have today?"}]
    assert "calendar" in router.route(history)

    # Gmail
    history = [{"role": "user", "content": "Any unread emails?"}]
    assert "gmail_read" in router.route(history)

    # Filesystem
    history = [{"role": "user", "content": "Move the folder to my documents."}]
    assert "filesystem" in router.route(history)

    # Reminders
    history = [{"role": "user", "content": "Mark that task as complete."}]
    assert "reminders" in router.route(history)


def test_ambiguous_action_query():
    router = CapabilityRouter()
    # No specific domain keywords, but an action verb is present
    history = [{"role": "user", "content": "Delete this."}]
    caps = router.route(history)
    # Should fallback to enabling all safe domains rather than breaking
    assert "filesystem" in caps
    assert "calendar" in caps
    assert "gmail_read" in caps
    assert "gmail_write" in caps


def test_contextual_routing():
    router = CapabilityRouter()
    # The user says something purely conversational / ambiguous,
    # but the previous assistant message used a calendar tool.
    history = [
        {"role": "user", "content": "What's my schedule?"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "type": "function",
                    "function": {"name": "list_events", "arguments": "{}"},
                }
            ],
        },
        {"role": "user", "content": "And tomorrow?"},
    ]
    caps = router.route(history)
    assert "calendar" in caps


def test_tool_allowance():
    router = CapabilityRouter()
    assert router.is_tool_allowed("list_events", {"calendar", "orchestration"}) is True
    assert (
        router.is_tool_allowed("list_events", {"gmail_read", "orchestration"}) is False
    )
    assert router.is_tool_allowed("execute_action_plan", {"orchestration"}) is True
    assert router.is_tool_allowed("execute_plan", {"orchestration"}) is False
    assert router.is_tool_allowed("unknown_tool", {"calendar"}) is False


def test_capability_router_matches_real_tool_registry():
    from backend.agent.core import AgentCore

    router = CapabilityRouter()
    agent = AgentCore(enable_memory=False)
    registered_names = set(agent.tool_registry._tools.keys())
    mapped_names = set(router.TOOL_CAPABILITIES.keys())

    # Every registered tool in ToolRegistry must have a capability mapping, and vice versa
    assert registered_names == mapped_names

    # Explicit verification of real ToolRegistry tool names across key domains
    for tool_name, expected_cap in (
        ("execute_action_plan", "orchestration"),
        ("propose_calendar_action_plan", "calendar"),
        ("summarize_email", "gmail_read"),
        ("send_email", "gmail_write"),
        ("create_event", "calendar"),
        ("create_reminder", "reminders"),
        ("read_file", "filesystem"),
        ("system_diagnostics", "system"),
    ):
        assert tool_name in registered_names
        assert router.is_tool_allowed(tool_name, {expected_cap}) is True


def test_placement_and_mail_queries_route_to_gmail_tools(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    from backend.agent.core import AgentCore

    router = CapabilityRouter()
    agent = AgentCore(enable_memory=False)
    all_tools = agent.tool_registry.get_all_tool_schemas()

    prompt = "go through my mails is there anything regarding placement or job"
    caps = router.route([{"role": "user", "content": prompt}])
    assert "gmail_read" in caps

    attached_names = {
        t["function"]["name"]
        for t in all_tools
        if router.is_tool_allowed(t["function"]["name"], caps)
    }
    assert {"search_emails", "read_emails", "get_email", "get_email_thread"}.issubset(
        attached_names
    )

    for query in (
        "check my mail",
        "any updates in my mailbox?",
        "unread messages?",
        "inbox updates please",
        "anything about placement?",
        "any job or jobs updates?",
        "interview invite?",
        "offer letter update",
        "message from recruiter",
        "status of my application",
    ):
        q_caps = router.route([{"role": "user", "content": query}])
        assert "gmail_read" in q_caps, f"Expected gmail_read for query: {query!r}"


@pytest.mark.asyncio
async def test_email_query_blocks_greeting_fallback_and_handles_missing_gmail_auth(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    from backend.agent.core import AgentCore
    from backend.agent.personality import SYSTEM_PROMPT

    assert "search_emails" in SYSTEM_PROMPT
    assert "read_emails" in SYSTEM_PROMPT
    assert "placement" in SYSTEM_PROMPT

    # 1. If the LLM tries to greet on an email check, AgentCore retries and nudges tool use
    class _ToolCallFunction:
        name = "search_emails"
        arguments = json.dumps({"query": "placement OR job OR interview OR recruiter"})

    class _ToolCall:
        id = "call_mail_1"
        type = "function"
        function = _ToolCallFunction()

    class _GreetingMessage:
        content = "Hello! I'm P.I.X.I.E. — Personal Intelligence eXecuting Ideas, Effortlessly. I'm ready whenever you are!"
        tool_calls = None

    class _ToolCallMessage:
        content = None
        tool_calls = [_ToolCall()]

    class _SummaryMessage:
        content = "You have one placement interview invite from Acme Corp."
        tool_calls = None

    class _Choice:
        def __init__(self, msg):
            self.message = msg

    class _Completion:
        def __init__(self, msg):
            self.choices = [_Choice(msg)]
            self.usage = None

    call_prompts = []
    call_tools = []
    responses = [
        _Completion(_GreetingMessage()),
        _Completion(_ToolCallMessage()),
        _Completion(_SummaryMessage()),
    ]

    class _FakeCompletions:
        async def create(self, **kwargs):
            call_prompts.append(kwargs.get("messages", []))
            call_tools.append(kwargs.get("tools") or [])
            return responses.pop(0)

    class _FakeChat:
        completions = _FakeCompletions()

    class _FakeClient:
        chat = _FakeChat()

    agent = AgentCore(db_path=":memory:", enable_memory=False)
    agent.governor.tpm_limit = 1000000
    agent.client = _FakeClient()

    with patch("backend.tools.gmail_read.GmailClient") as mock_client_cls:
        mock_service = mock_client_cls.return_value.service
        mock_service.users().messages().list.return_value.execute.return_value = {
            "messages": []
        }
        display, _spoken, _ = await agent.process_intent(
            "go through my mails is there anything regarding placement or job"
        )

    assert "placement interview invite" in display
    assert "ready whenever you are" not in display.lower()
    assert any(
        t.get("function", {}).get("name") == "search_emails" for t in call_tools[0]
    )
    assert not any(
        m.get("role") == "assistant"
        and "ready whenever you are" in str(m.get("content", "")).lower()
        for m in agent.conversation_history
    )

    # 2. When Gmail credentials/tokens are missing on the server, return explicit status (never greeting)
    monkeypatch.chdir(tmp_path)
    with patch.dict(os.environ, {"GROQ_API_KEY": "test-groq-key"}, clear=True):
        agent_unconfigured = AgentCore(db_path=":memory:", enable_memory=False)
        agent_unconfigured.governor.tpm_limit = 1000000

        class _AlwaysGreetingCompletions:
            async def create(self, **kwargs):
                return _Completion(_GreetingMessage())

        agent_unconfigured.client.chat.completions = _AlwaysGreetingCompletions()

        display_missing, _spoken_missing, _ = await agent_unconfigured.process_intent(
            "go through my mails is there anything regarding placement or job"
        )
        assert "Gmail is not connected" in display_missing
        assert "GMAIL_TOKEN_JSON" in display_missing
        assert "ready whenever you are" not in display_missing.lower()

        # Also verify direct tool invocation path when credentials are missing
        class _CallSearchCompletions:
            async def create(self, **kwargs):
                return _Completion(_ToolCallMessage())

        agent_tool_missing = AgentCore(db_path=":memory:", enable_memory=False)
        agent_tool_missing.governor.tpm_limit = 1000000
        agent_tool_missing.client.chat.completions = _CallSearchCompletions()

        display_tool_err, _, _ = await agent_tool_missing.process_intent(
            "go through my mails is there anything regarding placement or job"
        )
        assert "Gmail is not connected" in display_tool_err
        assert "GMAIL_TOKEN_JSON" in display_tool_err
