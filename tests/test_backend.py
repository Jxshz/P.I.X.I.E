import pytest
from fastapi.testclient import TestClient

from backend.agent.personality import SYSTEM_PROMPT, generate_spoken_response
from backend.main import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def isolate_global_db(tmp_path):
    from backend.main import agent, session_manager
    from backend.storage.usage_store import UsageStore

    isolated_usage = UsageStore(db_path=str(tmp_path / "test_global.db"))
    if hasattr(session_manager, "usage_store"):
        session_manager.usage_store = isolated_usage
    agent.usage_store = isolated_usage


def test_health_check():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_chat_endpoint_structure():
    pass


@pytest.fixture
def mock_agent(monkeypatch):
    from backend.main import agent

    agent.governor.tpm_limit = 1000000

    async def mock_process_intent(self, message: str) -> tuple[str, str, dict | None]:
        return "Mocked response", "Mocked spoken", None

    from backend.agent.core import AgentCore

    monkeypatch.setattr(AgentCore, "process_intent", mock_process_intent)


def test_frontend_healthcheck():
    from fastapi.testclient import TestClient

    from backend.main import app

    client = TestClient(app)
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "<html" in response.text


@pytest.mark.asyncio
async def test_agentcore_tools_preflight_rejection():
    """
    STRONG INTEGRATION REGRESSION TEST
    Proves that a realistic tool payload is sent to TokenGovernor,
    contributes to the estimate, and rejects the request BEFORE
    invoking the Groq provider.
    """
    from backend.agent.core import AgentCore, RateLimitException

    core = AgentCore(db_path=":memory:")

    # We will set a TPM limit that is enough for the messages alone,
    # but not enough when the tools payload is added.
    # The tools payload is ~5500 tokens. The messages are small.
    # Let's set TPM limit to 1000.
    core.governor.tpm_limit = 1000

    provider_invoked = False

    class MockCreate:
        async def create(self, **kwargs):
            nonlocal provider_invoked
            provider_invoked = True

            class MockMessage:
                content = "Response"
                tool_calls = None

            class MockChoice:
                message = MockMessage()

            class MockCompletion:
                choices = [MockChoice()]
                usage = None

            return MockCompletion()

    core.client.chat.completions = MockCreate()

    # Create a realistic message that triggers tool inclusion
    core.conversation_history = [
        {"role": "system", "content": "You are a helpful AI."},
        {
            "role": "user",
            "content": "Create a plan to organize my schedule and check my email.",
        },
    ]

    # With all tools selected, estimate should be ~5500 tokens
    # Since TPM limit is 3000, it should fail immediately.

    try:
        await core.process_intent(
            "Create a plan to organize my schedule and check my email."
        )
    except RateLimitException as e:
        assert "short-term processing limit" in e.message
    else:
        pytest.fail(
            "AgentCore did not reject the request despite TPM limit being too low for the tool payload."
        )

    # Assert the provider was NOT invoked
    assert not provider_invoked, (
        "Groq provider was invoked when preflight should have rejected the request!"
    )


def test_chat_endpoint_success(mock_agent):
    response = client.post("/chat", json={"message": "Hello"})
    assert response.status_code == 200
    assert "response" in response.json()
    assert response.json()["response"] == "Mocked response"
    assert response.json()["spoken_response"] == "Mocked spoken"


def test_voice_endpoint_success(mock_agent):
    response = client.post("/voice", json={"message": "Hello from voice"})
    assert response.status_code == 200
    assert "response" in response.json()
    assert response.json()["response"] == "Mocked response"
    assert response.json()["spoken_response"] == "Mocked spoken"


def test_chat_endpoint_display_formatting_end_to_end(monkeypatch):
    """
    Step 8 & Critical Question Test:
    Ensures that raw Groq completions containing markdown list items and bold tags
    are cleanly normalized by format_display_response() when served via FastAPI /chat.
    """
    raw_payload = (
        "Sure thing, Sir. Could you let me know which “premises” you're referring to?\n\n"
        "- **Physical premises** — the building or space you need to plan (layout, capacity, safety, etc.).\n"
        "- **Logical premises** — the assumptions or statements that form the basis of a plan or argument.\n\n"
        "A quick clarification will help me give you the most useful explanation."
    )

    class MockMessage:
        content = raw_payload
        tool_calls = None

    class MockChoice:
        message = MockMessage()

    class MockCompletion:
        choices = [MockChoice()]
        usage = None

    async def mock_create(**kwargs):
        return MockCompletion()

    from backend.main import agent

    monkeypatch.setattr(agent.client.chat.completions, "create", mock_create)

    response = client.post("/chat", json={"message": "explain about planning premises"})
    assert response.status_code == 200
    data = response.json()
    assert "**" not in data["response"]
    assert "***" not in data["response"]
    assert "##" not in data["response"]
    assert "---" not in data["response"]
    assert not any(l.strip().startswith("- ") for l in data["response"].split("\n"))
    assert (
        "Physical premises — the building or space you need to plan" in data["response"]
    )
    assert (
        "Logical premises — the assumptions or statements that form the basis"
        in data["response"]
    )


def test_system_prompt_loading():
    assert "P.I.X.I.E." in SYSTEM_PROMPT
    assert (
        "You are P.I.X.I.E. — Personal Intelligence eXecuting Ideas, Effortlessly."
        in SYSTEM_PROMPT
    )
    assert "Personal Intelligence eXecuting Ideas, Effortlessly" in SYSTEM_PROMPT
    assert '"who are you"' in SYSTEM_PROMPT
    assert '"what are you"' in SYSTEM_PROMPT
    assert "Sir" in SYSTEM_PROMPT


def test_speech_cleanup_bold():
    assert generate_spoken_response("Hello **Joshva**.") == "Hello Joshva."


def test_speech_cleanup_italic():
    assert generate_spoken_response("That is *important*.") == "That is important."


def test_speech_cleanup_heading():
    assert generate_spoken_response("## System Status") == "System Status"


def test_speech_cleanup_inline_code():
    assert generate_spoken_response("Run `python app.py`.") == "Run python app.py."


def test_speech_cleanup_markdown_link():
    assert (
        generate_spoken_response("Open the [dashboard](https://example.com).")
        == "Open the dashboard."
    )


def test_speech_cleanup_bullet():
    assert generate_spoken_response("- Open Safari") == "Open Safari"


def test_speech_cleanup_stray_markdown():
    assert generate_spoken_response("Hello **world** *again*.") == "Hello world again."


def test_speech_cleanup_contractions():
    assert (
        generate_spoken_response("I'm ready and I don't have a problem.")
        == "I'm ready and I don't have a problem."
    )


def test_speech_cleanup_pixie_pronunciation():
    spoken = generate_spoken_response("P.I.X.I.E. is here.")
    assert "Pixie" in spoken
    assert "P.I.X.I.E." not in spoken


def test_speech_cleanup_mixed_markdown():
    text = "## Status\n\nP.I.X.I.E. is **online**.\n\n- Voice is ready\n- Backend is healthy"
    spoken = generate_spoken_response(text)
    assert spoken == "Status Pixie is online. Voice is ready, Backend is healthy."


import asyncio
import time

import pytest

from backend.agent.token_governor import Reservation, TokenGovernor


def test_governor_initializes():
    gov = TokenGovernor()
    assert gov.rpm_limit > 0
    assert gov.tpm_limit > 0
    assert gov.rpd_limit > 0
    assert gov.tpd_limit > 0


def test_governor_allowed():
    gov = TokenGovernor()
    is_allowed, msg, res = gov.preflight([{"role": "user", "content": "Hello"}])
    assert is_allowed is True
    assert msg == ""
    assert isinstance(res, Reservation)


def test_governor_rpm_limit(monkeypatch):
    gov = TokenGovernor()
    gov.rpm_limit = 2
    is_allowed, msg, res1 = gov.preflight([{"role": "user", "content": "Hello"}])
    gov.record_usage(res1)
    is_allowed, msg, res2 = gov.preflight([{"role": "user", "content": "Hello"}])
    gov.record_usage(res2)
    is_allowed, msg, res3 = gov.preflight([{"role": "user", "content": "Hello"}])
    assert is_allowed is False
    assert "quickly" in msg
    assert res3 is None


def test_governor_tpm_limit():
    gov = TokenGovernor()
    gov.tpm_limit = 100
    gov.max_completion_tokens = 10
    # Use a large string to exceed 90 input tokens. ~375 tokens + 10 completion = 385 tokens.
    is_allowed, msg, res = gov.preflight([{"role": "user", "content": "A" * 1000}])
    assert is_allowed is False
    assert "short-term" in msg
    assert res is None


def test_governor_rpd_limit():
    gov = TokenGovernor()
    gov.rpd_limit = 2
    is_allowed, msg, res1 = gov.preflight([{"role": "user", "content": "Hello"}])
    gov.record_usage(res1)
    is_allowed, msg, res2 = gov.preflight([{"role": "user", "content": "Hello"}])
    gov.record_usage(res2)
    is_allowed, msg, res3 = gov.preflight([{"role": "user", "content": "Hello"}])
    assert is_allowed is False
    assert "today" in msg
    assert res3 is None


def test_governor_tpd_limit():
    gov = TokenGovernor()
    gov.tpd_limit = 50
    gov.max_completion_tokens = 5
    # ~37 tokens + 5 completion = 42 tokens
    is_allowed, msg, res1 = gov.preflight([{"role": "user", "content": "A" * 100}])
    gov.record_usage(res1)
    is_allowed, msg, res2 = gov.preflight([{"role": "user", "content": "A" * 100}])
    assert is_allowed is False
    assert "today" in msg
    assert res2 is None


def test_governor_usage_recorded():
    gov = TokenGovernor()
    _is_allowed, _msg, res = gov.preflight([{"role": "user", "content": "Hello"}])
    gov.record_usage(res)
    status = gov.get_status()
    assert status["requests_minute"] == 1
    assert status["tokens_minute"] == res.tokens


def test_governor_usage_from_groq_object():
    class MockUsage:
        total_tokens = 42

    gov = TokenGovernor()
    _is_allowed, _msg, res = gov.preflight([{"role": "user", "content": "Hello"}])
    gov.record_usage(res, MockUsage())
    assert gov.get_status()["tokens_minute"] == 42


def test_governor_missing_groq_usage():
    gov = TokenGovernor()
    _is_allowed, _msg, res = gov.preflight([{"role": "user", "content": "Hello"}])
    gov.record_usage(res, None)
    assert gov.get_status()["tokens_minute"] == res.tokens


def test_minute_window_resets(monkeypatch):
    gov = TokenGovernor()
    current_time = 1000.0
    monkeypatch.setattr(time, "time", lambda: current_time)

    _is_allowed, _msg, res = gov.preflight([{"role": "user", "content": "Hello"}])
    gov.record_usage(res)

    current_time = 1061.0  # 61 seconds later
    status = gov.get_status()
    assert status["requests_minute"] == 0
    assert status["tokens_minute"] == 0
    assert status["requests_day"] == 1
    assert status["tokens_day"] == res.tokens


def test_day_window_resets(monkeypatch):
    gov = TokenGovernor()
    current_time = 1000.0
    monkeypatch.setattr(time, "time", lambda: current_time)

    _is_allowed, _msg, res = gov.preflight([{"role": "user", "content": "Hello"}])
    gov.record_usage(res)

    current_time = 87401.0  # 1 day + 1 second later
    status = gov.get_status()
    assert status["requests_day"] == 0
    assert status["tokens_day"] == 0


@pytest.mark.asyncio
async def test_context_trimming():
    from backend.agent.core import AgentCore

    core = AgentCore(db_path=":memory:")
    core.governor.tpm_limit = 1000000
    # Fill context with many messages
    core.conversation_history = [{"role": "system", "content": "SYS"}]
    for i in range(20):
        core.conversation_history.append({"role": "user", "content": "A" * 1000})
        core.conversation_history.append({"role": "assistant", "content": "B" * 1000})

    class MockMessage:
        content = "Response"
        tool_calls = None

    class MockChoice:
        message = MockMessage()

    class MockCompletion:
        choices = [MockChoice()]
        usage = None

    class MockCreate:
        async def create(self, **kwargs):
            return MockCompletion()

    core.client.chat.completions = MockCreate()

    await core.process_intent("Diagnostic check")

    assert core.conversation_history[0]["role"] == "system"
    assert core.conversation_history[-2]["role"] == "user"
    assert core.conversation_history[-2]["content"] == "Diagnostic check"
    # Should have trimmed significantly
    assert len(core.conversation_history) < 41


@pytest.mark.asyncio
async def test_governor_denial_does_not_call_groq():
    from backend.agent.core import AgentCore

    core = AgentCore(db_path=":memory:")
    core.governor.rpm_limit = 0  # Force denial

    groq_called = False

    class MockCreate:
        async def create(self, **kwargs):
            nonlocal groq_called
            groq_called = True

    core.client.chat.completions = MockCreate()

    from backend.agent.core import RateLimitException

    with pytest.raises(RateLimitException) as excinfo:
        await core.process_intent("Diagnostic check")
    assert groq_called is False
    assert "quickly" in str(excinfo.value)

    # Ensure user message wasn't stuck in history
    assert len(core.conversation_history) == 1
    assert core.conversation_history[0]["role"] == "system"


@pytest.mark.asyncio
async def test_failed_groq_releases_reservation():
    from backend.agent.core import AgentCore

    core = AgentCore(db_path=":memory:")

    class MockCreateError:
        async def create(self, **kwargs):
            raise ValueError("Groq API Timeout")

    core.client.chat.completions = MockCreateError()

    resp, _spoken, _ = await core.process_intent("Diagnostic check")
    assert "Error connecting" in resp

    # Check that reservation is released (usage should be 0)
    status = core.governor.get_status()
    assert status["requests_minute"] == 0
    assert status["tokens_minute"] == 0


@pytest.mark.asyncio
async def test_concurrent_requests_do_not_double_admit():
    from backend.agent.core import AgentCore

    core = AgentCore(db_path=":memory:")
    core.governor.tpm_limit = 1000000
    core.governor.rpm_limit = 1

    # We will simulate a slow Groq call to ensure concurrency gap is closed
    class SlowMockCreate:
        async def create(self, **kwargs):
            await asyncio.sleep(0.1)

            class MockMessage:
                content = "Response"
                tool_calls = None

            class MockChoice:
                message = MockMessage()

            class MockCompletion:
                choices = [MockChoice()]
                usage = None

            return MockCompletion()

    core.client.chat.completions = SlowMockCreate()

    # Fire two requests concurrently
    task1 = asyncio.create_task(core.process_intent("Hello 1"))
    task2 = asyncio.create_task(core.process_intent("Hello 2"))

    res1, res2 = await asyncio.gather(task1, task2, return_exceptions=True)

    from backend.agent.core import RateLimitException

    exceptions = [r for r in (res1, res2) if isinstance(r, RateLimitException)]
    successes = [r for r in (res1, res2) if not isinstance(r, Exception)]

    assert len(exceptions) == 1
    assert len(successes) == 1
    assert "quickly" in exceptions[0].message
    assert "Response" in successes[0][0]


@pytest.mark.asyncio
async def test_governor_failure_fails_closed():
    from backend.agent.core import AgentCore

    core = AgentCore(db_path=":memory:")

    # Force a failure inside the governor
    def failing_preflight(*args, **kwargs):
        raise ValueError("Governor crashed")

    core.governor.preflight = failing_preflight

    resp, _spoken, _ = await core.process_intent("Diagnostic check")
    assert "experiencing issues" in resp


def test_status_endpoint_structure():
    response = client.get("/status")
    assert response.status_code == 200
    data = response.json()

    assert data["status"] == "online"
    assert "model" in data
    assert "requests_minute" in data
    assert "tokens_minute" in data
    assert "requests_day" in data
    assert "tokens_day" in data
    assert "rpm_limit" in data
    assert "tpm_limit" in data
    assert "rpd_limit" in data
    assert "tpd_limit" in data
    assert "rpm_remaining" in data
    assert "tpm_remaining" in data
    assert "rpd_remaining" in data
    assert "tpd_remaining" in data

    # Ensure remaining calculates correctly
    assert data["rpm_remaining"] == max(0, data["rpm_limit"] - data["requests_minute"])
    assert data["tpm_remaining"] == max(0, data["tpm_limit"] - data["tokens_minute"])

    # Ensure no secrets leaked
    assert "api_key" not in str(data).lower()
    assert "gsk_" not in str(data).lower()
    assert "aiza" not in str(data).lower()


@pytest.mark.asyncio
async def test_status_updates_after_request():
    from backend.main import agent

    # Reset governor for clean test
    agent.governor._minute_window.clear()
    agent.governor._day_window.clear()

    class MockMessage:
        content = "Response"
        tool_calls = None

    class MockChoice:
        message = MockMessage()

    class MockUsage:
        total_tokens = 42

    class MockCompletion:
        choices = [MockChoice()]
        usage = MockUsage()

    class MockCreate:
        async def create(self, **kwargs):
            return MockCompletion()

    # Swap out the groq client
    agent.client.chat.completions = MockCreate()

    # Clear history so estimate is deterministic
    agent.conversation_history = [{"role": "system", "content": "SYS"}]

    # Initial status
    resp1 = client.get("/status")
    assert resp1.json()["requests_minute"] == 0
    assert resp1.json()["tokens_minute"] == 0

    # Make a chat request via the real endpoint (which calls real process_intent, using mocked Groq)
    chat_resp = client.post("/chat", json={"message": "System status check"})
    assert chat_resp.status_code == 200

    # Check status again
    resp2 = client.get("/status")
    data2 = resp2.json()
    assert data2["requests_minute"] == 1
    # 42 total tokens from the MockUsage
    assert data2["tokens_minute"] == 42
    assert data2["rpm_remaining"] == data2["rpm_limit"] - 1
    assert data2["tpm_remaining"] == data2["tpm_limit"] - 42


def test_chat_endpoint_429():
    from backend.main import agent

    # Force governor denial
    old_limit = agent.governor.rpm_limit
    agent.governor.rpm_limit = 0

    response = client.post("/chat", json={"message": "Diagnostic check"})

    agent.governor.rpm_limit = old_limit

    assert response.status_code == 429
    data = response.json()
    assert "response" in data
    assert "quickly" in data["response"]


def test_p04_bearer_auth_enforcement(monkeypatch):
    # Unset -> backwards-compatible local access without Bearer header
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    assert client.get("/status").status_code == 200

    # Set PIXIE_API_TOKEN -> /health and static frontend assets stay public, APIs require Bearer auth
    token = "pixie-mesh-test-token-9f8e"
    monkeypatch.setenv("PIXIE_API_TOKEN", token)

    for public_path in ("/health", "/", "/index.html", "/app.js", "/styles.css"):
        pub_resp = client.get(public_path)
        assert pub_resp.status_code == 200, (
            f"Expected 200 for public path {public_path}"
        )

    protected_calls = [
        ("GET", "/status", None),
        ("GET", "/usage/history", None),
        ("GET", "/sessions", None),
        ("POST", "/sessions", {"title": "Auth Check"}),
        ("POST", "/chat", {"message": "Hello"}),
        ("POST", "/voice", {"message": "Hello"}),
        ("POST", "/confirm", {"confirmation_id": "abc", "approved": False}),
        ("POST", "/api/clear", {}),
        ("DELETE", "/sessions/nonexistent", None),
    ]

    for method, path, json_body in protected_calls:
        # Missing Authorization header -> 401
        r_no_auth = client.request(method, path, json=json_body)
        assert r_no_auth.status_code == 401, (
            f"{method} {path} did not return 401 without token"
        )
        assert r_no_auth.headers.get("www-authenticate") == "Bearer"

        # Wrong token -> 401
        r_bad_tok = client.request(
            method,
            path,
            json=json_body,
            headers={"Authorization": "Bearer wrong-token"},
        )
        assert r_bad_tok.status_code == 401

        # Wrong auth scheme -> 401
        r_bad_scheme = client.request(
            method,
            path,
            json=json_body,
            headers={"Authorization": f"Basic {token}"},
        )
        assert r_bad_scheme.status_code == 401

    # Valid Bearer token unlocks protected endpoints
    auth_headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/status", headers=auth_headers).status_code == 200
    assert client.get("/usage/history", headers=auth_headers).status_code == 200
    assert client.get("/sessions", headers=auth_headers).status_code == 200
    assert (
        client.post(
            "/sessions", json={"title": "Authorized"}, headers=auth_headers
        ).status_code
        == 201
    )


def test_p04_cors_hardening(monkeypatch):
    from backend.main import _get_allowed_origins

    monkeypatch.delenv("PIXIE_ALLOWED_ORIGINS", raising=False)
    defaults = _get_allowed_origins()
    assert "*" not in defaults
    assert defaults == [
        "http://127.0.0.1:8000",
        "http://localhost:8000",
        "tauri://localhost",
        "http://tauri.localhost",
        "https://tauri.localhost",
    ]

    monkeypatch.setenv(
        "PIXIE_ALLOWED_ORIGINS",
        "http://100.64.1.2:8000/, https://pixie.tailnet.ts.net",
    )
    assert _get_allowed_origins() == [
        "http://100.64.1.2:8000",
        "https://pixie.tailnet.ts.net",
        "http://tauri.localhost",
        "https://tauri.localhost",
    ]

    # Allowed origin receives CORS headers on GET and preflight OPTIONS
    for origin in (
        "http://127.0.0.1:8000",
        "http://localhost:8000",
        "tauri://localhost",
        "http://tauri.localhost",
        "https://tauri.localhost",
    ):
        r_get = client.get("/health", headers={"Origin": origin})
        assert r_get.headers.get("access-control-allow-origin") == origin

        r_opt = client.options(
            "/status",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "Authorization,Content-Type",
            },
        )
        assert r_opt.status_code == 200
        assert r_opt.headers.get("access-control-allow-origin") == origin

    # Even 401 Unauthorized from allowed origin preserves CORS headers
    monkeypatch.setenv("PIXIE_API_TOKEN", "cors-test-token")
    r_401 = client.get("/status", headers={"Origin": "http://localhost:8000"})
    assert r_401.status_code == 401
    assert r_401.headers.get("access-control-allow-origin") == "http://localhost:8000"

    # Disallowed origin never receives wildcard or echoed Allow-Origin
    r_evil = client.get("/health", headers={"Origin": "https://evil.example.com"})
    assert "access-control-allow-origin" not in r_evil.headers


def test_p04_main_host_config():
    from pathlib import Path

    main_src = Path("/Users/novus/Documents/P.I.X.I.E/backend/main.py").read_text(
        encoding="utf-8"
    )
    assert "127.0.1.1" not in main_src
    assert 'os.getenv("PIXIE_HOST", "127.0.0.1")' in main_src


def test_p12_upstream_rate_limit_error_propagates_429_and_retry_after():
    import time
    from unittest.mock import AsyncMock

    import groq
    import httpx

    from backend.agent.core import PendingConfirmation
    from backend.main import session_manager

    sid = client.post("/sessions", json={"title": "Upstream 429"}).json()["id"]
    target_agent = session_manager.get_session(sid)

    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    resp = httpx.Response(429, headers={"Retry-After": "17"}, request=req)
    rate_err = groq.RateLimitError(
        "Rate limit exceeded upstream", response=resp, body=None
    )

    target_agent.client.chat.completions.create = AsyncMock(side_effect=rate_err)

    # /chat returns HTTP 429 + Retry-After header and leaves zero orphaned user messages
    r_chat = client.post("/chat", json={"message": "Trigger 429", "session_id": sid})
    assert r_chat.status_code == 429
    assert r_chat.headers.get("retry-after") == "17"
    assert session_manager.session_store.get_messages(sid) == []

    # /voice also returns HTTP 429 + Retry-After header and leaves zero orphaned user messages
    r_voice = client.post("/voice", json={"message": "Voice 429", "session_id": sid})
    assert r_voice.status_code == 429
    assert r_voice.headers.get("retry-after") == "17"
    assert session_manager.session_store.get_messages(sid) == []

    # /confirm also propagates upstream 429 with Retry-After header
    conf_id = "conf-429-test"
    target_agent.pending_confirmations[conf_id] = PendingConfirmation(
        confirmation_id=conf_id,
        tool_call_id="tc-429",
        tool_name="system_diagnostics",
        arguments_json="{}",
        created_at=time.time(),
        expires_at=time.time() + 300,
        session_id=sid,
    )
    target_agent.conversation_history.append(
        {"role": "tool", "content": f"[PENDING_CONFIRMATION_{conf_id}]"}
    )
    r_confirm = client.post(
        "/confirm",
        json={"confirmation_id": conf_id, "approved": True, "session_id": sid},
    )
    assert r_confirm.status_code == 429
    assert r_confirm.headers.get("retry-after") == "17"

    # UsageStore recorded all 3 rate limit blocks and governor kept zero leaked reservations
    hist = session_manager.usage_store.get_daily_history(days=1)["days"]
    assert hist[0]["rate_limit_blocks"] == 3
    assert session_manager.governor.get_status()["requests_minute"] == 0


def test_p12_local_preflight_block_rolls_back_user_message_in_db():
    from backend.main import session_manager

    sid = client.post("/sessions", json={"title": "Preflight Rollback"}).json()["id"]
    old_rpm = session_manager.governor.rpm_limit
    session_manager.governor.rpm_limit = 0
    try:
        r = client.post(
            "/chat", json={"message": "Should not stay in DB", "session_id": sid}
        )
        assert r.status_code == 429
        assert r.headers.get("retry-after") == "60"
        assert session_manager.session_store.get_messages(sid) == []
        agent_inst = session_manager.get_session(sid)
        assert len(agent_inst.conversation_history) == 1
        assert agent_inst.conversation_history[0]["role"] == "system"
    finally:
        session_manager.governor.rpm_limit = old_rpm


def test_p12_provider_error_sanitizes_traces_headers_and_secrets():
    from unittest.mock import AsyncMock

    from backend.main import session_manager

    sid = client.post("/sessions", json={"title": "Sanitize Err"}).json()["id"]
    target_agent = session_manager.get_session(sid)

    raw_leaky_error = RuntimeError(
        "Traceback (most recent call last):\n"
        '  File "/Users/novus/Documents/P.I.X.I.E/backend/agent/core.py", line 99\n'
        "headers={'Authorization': 'Bearer gsk_1234567890abcdefghijklmnop', 'x-request-id': 'req_999'}"
    )
    target_agent.client.chat.completions.create = AsyncMock(side_effect=raw_leaky_error)

    res = client.post("/chat", json={"message": "Diagnostic check", "session_id": sid})
    assert res.status_code == 200
    body = res.json()
    for text in (
        body["response"],
        body["spoken_response"] or "",
        target_agent.conversation_history[-1]["content"],
        session_manager.session_store.get_messages(sid)[-1]["content"],
    ):
        assert "Traceback" not in text
        assert "gsk_" not in text
        assert "x-request-id" not in text
        assert "/Users/novus" not in text
        assert "Authorization" not in text
        assert "Error connecting to Groq API:" in text
