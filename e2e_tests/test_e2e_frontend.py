import json
import os
import re
import subprocess
import time
import urllib.request

import pytest
from playwright.sync_api import Page, Route, expect

E2E_API_TOKEN = "e2e-pixie-token"


@pytest.fixture(scope="session", autouse=True)
def start_servers(tmp_path_factory):
    temp_dir = tmp_path_factory.mktemp("e2e_data")
    db_path = str(temp_dir / "e2e.db")

    backend_env = os.environ.copy()
    backend_env["PYTHONPATH"] = "."
    backend_env["DB_PATH"] = db_path
    backend_env["PIXIE_API_TOKEN"] = E2E_API_TOKEN
    backend_env["DISABLE_SCHEDULER"] = "1"

    backend_process = subprocess.Popen(
        [
            ".venv/bin/uvicorn",
            "backend.main:app",
            "--port",
            "8000",
            "--host",
            "127.0.0.1",
        ],
        env=backend_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    frontend_process = subprocess.Popen(
        [".venv/bin/python", "-m", "http.server", "8081", "--directory", "frontend"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    no_proxy_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.time() + 15.0
    while time.time() < deadline:
        try:
            with no_proxy_opener.open("http://127.0.0.1:8000/health", timeout=1.0) as resp:
                if resp.status == 200:
                    break
        except Exception:
            time.sleep(0.2)
    else:
        backend_process.terminate()
        frontend_process.terminate()
        raise RuntimeError("Backend server did not become healthy within 15s.")

    time.sleep(0.5)
    yield

    backend_process.terminate()
    frontend_process.terminate()
    backend_process.wait(timeout=5)
    frontend_process.wait(timeout=5)


def _install_mock_backend(page: Page) -> dict:
    """Seeds auth token and intercepts /chat and /api/* routes cleanly via page.route."""
    state = {
        "session_id": "sess-e2e-1",
        "messages": [],
        "auth_headers_seen": [],
        "external_leak_detected": False,
        "memories": [
            {
                "id": "mem-1",
                "category": "user_preference",
                "key": "editor",
                "value": "VS Code",
                "is_active": True,
            }
        ],
    }

    page.add_init_script(
        f"""
        localStorage.setItem('pixie_api_token', {json.dumps(E2E_API_TOKEN)});
        localStorage.setItem('pixie_voice_enabled', 'false');
        """
    )

    def handle_api(route: Route) -> None:
        req = route.request
        url = req.url
        cors_headers = {
            "Access-Control-Allow-Origin": "http://127.0.0.1:8081",
            "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
            "Access-Control-Allow-Headers": "Authorization, Content-Type, X-Pixie-Storage-Unlock",
        }
        if req.method == "OPTIONS":
            route.fulfill(status=204, headers=cors_headers, body="")
            return

        if not url.startswith("http://127.0.0.1:8081") and not url.startswith(
            "http://127.0.0.1:8000"
        ):
            if "authorization" in req.headers or "x-pixie-storage-unlock" in req.headers:
                state["external_leak_detected"] = True
            route.abort()
            return

        def json_ok(payload: object, status: int = 200) -> None:
            route.fulfill(
                status=status,
                content_type="application/json",
                headers=cors_headers,
                body=json.dumps(payload),
            )

        if url.startswith("http://127.0.0.1:8000"):
            auth_val = req.headers.get("authorization", "")
            state["auth_headers_seen"].append(auth_val)
            if auth_val != f"Bearer {E2E_API_TOKEN}":
                route.fulfill(
                    status=401,
                    content_type="application/json",
                    headers={**cors_headers, "WWW-Authenticate": "Bearer"},
                    body=json.dumps({"detail": "Unauthorized"}),
                )
                return

        if url.endswith("/api/tts"):
            route.fulfill(status=200, content_type="audio/mpeg", headers=cors_headers, body=b"")
            return

        if "/sessions/" in url and url.endswith("/messages"):
            json_ok(state["messages"])
            return

        if url.endswith("/api/sessions/active"):
            json_ok(
                {
                    "session_id": state["session_id"],
                    "message_count": len(state["messages"]),
                    "session": {
                        "id": state["session_id"],
                        "title": "E2E Mock Session",
                    },
                }
            )
            return

        if "/sessions" in url:
            if req.method == "POST":
                json_ok({"id": state["session_id"], "title": "E2E Mock Session"}, status=201)
            elif url.endswith(f"/{state['session_id']}"):
                json_ok({"id": state["session_id"], "title": "E2E Mock Session"})
            else:
                json_ok([{"id": state["session_id"], "title": "E2E Mock Session"}])
            return

        if url.endswith("/chat") and req.method == "POST":
            body = json.loads(req.post_data or "{}")
            msg_text = body.get("message", "")
            state["messages"].append({"role": "user", "content": msg_text})
            if "delete" in msg_text.lower() or "calendar" in msg_text.lower():
                reply_payload = {
                    "response": "Please confirm this action.",
                    "spoken_response": "Please confirm this action.",
                    "action_required": {
                        "confirmation_id": "conf-e2e-1",
                        "tool_name": "delete_file",
                        "arguments": {"path": "tmp.txt"},
                    },
                    "session_id": state["session_id"],
                }
            else:
                reply_payload = {
                    "response": "All systems operational, Sir.",
                    "spoken_response": "All systems operational, Sir.",
                    "action_required": None,
                    "session_id": state["session_id"],
                }
            state["messages"].append(
                {"role": "assistant", "content": reply_payload["response"]}
            )
            json_ok(reply_payload)
            return

        if url.endswith("/confirm") and req.method == "POST":
            body = json.loads(req.post_data or "{}")
            approved = bool(body.get("approved"))
            msg = "Action executed." if approved else "Action cancelled, Sir."
            json_ok(
                {
                    "response": msg,
                    "spoken_response": msg,
                    "action_required": None,
                    "session_id": state["session_id"],
                }
            )
            return

        if url.endswith(("/api/usage", "/status")):
            json_ok(
                {
                    "system_status": "ACTIVE",
                    "killed": False,
                    "storage_locked": False,
                    "governor_status": "OPTIMAL",
                    "active_provider": "groq",
                    "active_model": "llama-3.3-70b-versatile",
                    "fallback_model": "llama-3.1-8b-instant",
                    "requests_minute": 1,
                    "rpm_limit": 30,
                    "tokens_minute": 120,
                    "tpm_limit": 8000,
                    "requests_day": 5,
                    "rpd_limit": 1000,
                    "tokens_day": 450,
                    "tpd_limit": 200000,
                    "tokens_today": 450,
                    "requests_today": 5,
                    "remaining_requests_minute": 29,
                    "remaining_tokens_minute": 7880,
                    "remaining_requests_day": 995,
                    "remaining_tokens_day": 199550,
                    "connected_devices": ["mac"],
                }
            )
            return

        if url.endswith("/usage/history"):
            json_ok(
                {
                    "days": [
                        {
                            "date": "2026-12-01",
                            "requests": 5,
                            "tokens": 450,
                            "rate_limit_blocks": 0,
                        }
                    ]
                }
            )
            return

        if url.endswith("/api/tasks"):
            json_ok(
                {
                    "counts": {
                        "RUNNING": 0,
                        "WAITING_APPROVAL": 0,
                        "QUEUED_DEVICE": 1,
                        "COMPLETED": 1,
                        "FAILED": 0,
                    },
                    "tasks": [
                        {
                            "id": "dq-e2e-1",
                            "source": "device_queue",
                            "status": "QUEUED_DEVICE",
                            "title": "Transfer notes.txt -> mac",
                            "detail": "mac · write_binary_file",
                            "can_retry": False,
                            "can_cancel": True,
                        }
                    ],
                }
            )
            return

        if url.endswith("/api/devices/status"):
            json_ok(
                {
                    "connected_devices": ["mac"],
                    "devices": [{"device_id": "mac", "online": True, "queued_count": 1}],
                    "queued_counts": {"mac": 1},
                }
            )
            return

        if url.endswith("/api/automations"):
            json_ok({"automations": [], "count": 0})
            return

        if "/api/memory" in url:
            json_ok({"memories": state["memories"], "count": len(state["memories"])})
            return

        if url.endswith("/api/tts/voices"):
            json_ok({"selected_voice": "en-GB-RyanNeural", "voices": []})
            return

        route.continue_()

    page.route("http://127.0.0.1:8000/**", handle_api)
    return state


def test_welcome_screen_and_six_state_orb(page: Page):
    state = _install_mock_backend(page)
    page.goto("http://127.0.0.1:8081")

    expect(page).to_have_title("P.I.X.I.E.")
    expect(page.locator("#hero-stage")).to_be_visible()
    expect(page.locator(".hero-brand-wordmark")).to_have_text("P.I.X.I.E.")
    expect(page.locator("#plasma-orb-canvas")).to_be_visible()
    expect(page.locator("#initial-greeting")).to_contain_text(
        re.compile(r"Good (morning|afternoon|evening), Sir\.")
    )

    orb_box = page.locator("#plasma-orb-canvas").bounding_box()
    assert orb_box is not None and orb_box["width"] > 0 and orb_box["height"] > 0

    for orb_state in ("IDLE", "LISTENING", "PROCESSING", "SPEAKING", "ERROR", "INTERRUPTED"):
        page.evaluate(f"window.setStatus('{orb_state}')")
        expect(page.locator("body")).to_have_attribute("data-state", orb_state)
        expect(page.locator("#agent-status")).to_have_text(orb_state)

    assert len(state["auth_headers_seen"]) > 0
    assert all(h == f"Bearer {E2E_API_TOKEN}" for h in state["auth_headers_seen"])


def test_chat_rendering_and_confirmation_flow(page: Page):
    _install_mock_backend(page)
    page.goto("http://127.0.0.1:8081")
    expect(page.locator("#initial-greeting")).to_be_visible()

    user_input = page.locator("#user-input")
    user_input.fill("System status check")
    user_input.press("Enter")

    expect(page.locator("#chat-box")).to_be_visible()
    expect(page.locator(".message.user-msg .message-content").last).to_have_text(
        "System status check"
    )
    expect(page.locator(".message.system-msg .message-content").last).to_contain_text(
        "All systems operational, Sir."
    )

    user_input.fill("Please delete tmp.txt")
    user_input.press("Enter")

    confirmation_card = page.locator(".confirmation-card")
    expect(confirmation_card).to_be_visible()
    reject_btn = confirmation_card.locator(".danger-btn:has-text('Reject')")
    expect(reject_btn).to_be_visible()
    reject_btn.click()

    expect(page.locator("#chat-box")).to_contain_text("Action cancelled, Sir.")


def test_drawer_tabs_telemetry_tasks_memory(page: Page):
    _install_mock_backend(page)
    page.goto("http://127.0.0.1:8081")

    dashboard = page.locator("#usage-dashboard")
    expect(dashboard).to_be_hidden()

    page.locator("#usage-toggle-btn").click()
    expect(dashboard).to_be_visible()

    # 1. Telemetry tab active by default
    expect(page.locator("#drawer-telemetry-panel")).to_be_visible()
    expect(page.locator("#tokens-today")).to_have_text("450")

    # 2. Switch to Tasks tab
    page.locator("#drawer-tab-tasks").click()
    expect(page.locator("#drawer-tasks-panel")).to_be_visible()
    expect(page.locator("#drawer-telemetry-panel")).to_be_hidden()
    expect(page.locator("#task-centre-list")).to_contain_text("Transfer notes.txt -> mac")

    # 3. Switch to Memory tab
    page.locator("#drawer-tab-memory").click()
    expect(page.locator("#drawer-memory-panel")).to_be_visible()
    expect(page.locator("#drawer-tasks-panel")).to_be_hidden()
    expect(page.locator("#memory-list")).to_contain_text("VS Code")


def test_mobile_viewport_responsiveness(page: Page):
    _install_mock_backend(page)
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("http://127.0.0.1:8081")

    expect(page.locator(".app-header")).to_be_visible()
    expect(page.locator("#plasma-orb-canvas")).to_be_visible()
    expect(page.locator("#user-input")).to_be_visible()
    expect(page.locator("#send-btn")).to_be_visible()

    overflow = page.evaluate(
        "() => document.documentElement.scrollWidth > window.innerWidth"
    )
    assert overflow is False
