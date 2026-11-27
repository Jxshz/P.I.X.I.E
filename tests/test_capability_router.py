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
    assert router.is_tool_allowed("list_events", {"gmail", "orchestration"}) is False
    assert router.is_tool_allowed("execute_plan", {"orchestration"}) is True
    assert router.is_tool_allowed("unknown_tool", {"calendar"}) is False
