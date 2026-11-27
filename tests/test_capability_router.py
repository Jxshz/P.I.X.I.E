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
