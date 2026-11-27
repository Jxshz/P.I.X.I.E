import os
import re
import subprocess
import time

import pytest
from playwright.sync_api import Page, expect


@pytest.fixture(scope="session", autouse=True)
def start_servers(tmp_path_factory):
    # Set up temporary database for tests to avoid polluting real dev DB
    temp_dir = tmp_path_factory.mktemp("e2e_data")
    db_path = str(temp_dir / "e2e.db")

    # Start Backend
    backend_env = os.environ.copy()
    backend_env["PYTHONPATH"] = "."
    backend_env["DB_PATH"] = db_path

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
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    # Start Frontend
    frontend_process = subprocess.Popen(
        [".venv/bin/python", "-m", "http.server", "8081", "--directory", "frontend"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    # Wait for servers to start
    time.sleep(3)

    yield

    # Cleanup
    backend_process.terminate()
    frontend_process.terminate()
    backend_process.wait()
    frontend_process.wait()


def test_load_and_session_initialization(page: Page):
    page.goto("http://localhost:8081")

    # Check if UI loaded
    expect(page).to_have_title("P.I.X.I.E.")

    # Verify initial greeting
    greeting = page.locator(".message.system-msg .message-content").first
    expect(greeting).to_contain_text(
        re.compile(r"Good (morning|afternoon|evening), Sir\.")
    )

    # Open sidebar to verify a session was created
    page.locator("#chat-history-btn").click()
    session_item = page.locator(".session-item").first
    expect(session_item).to_be_visible(timeout=10000)


def test_chat_interaction(page: Page):
    page.goto("http://localhost:8081")

    # Send a message
    user_input = page.locator("#user-input")
    user_input.fill("Hello PIXIE, this is an E2E test.")
    page.locator("#send-btn").click()

    # Wait for user message to appear
    user_msg = page.locator(".message.user-msg .message-content").last
    expect(user_msg).to_have_text("Hello PIXIE, this is an E2E test.")

    # Wait for system response
    system_msgs = page.locator(".message.system-msg .message-content")
    expect(system_msgs).to_have_count(2, timeout=15000)  # Initial greeting + response


def test_dashboard_toggle(page: Page):
    page.goto("http://localhost:8081")

    dashboard = page.locator("#usage-dashboard")
    expect(dashboard).to_be_hidden()

    page.locator("#usage-toggle-btn").click()
    expect(dashboard).to_be_visible()

    # Check tokens-today element
    expect(page.locator("#tokens-today")).to_be_visible(timeout=10000)


def test_history_persistence(page: Page):
    page.goto("http://localhost:8081")

    msg_text = "Remember that my favorite color is magenta."
    user_input = page.locator("#user-input")
    user_input.fill(msg_text)
    page.locator("#send-btn").click()

    expect(page.locator(".message.user-msg .message-content").last).to_have_text(
        msg_text
    )

    # Wait for backend response to ensure it was saved
    expect(page.locator(".message.system-msg .message-content")).to_have_count(
        2, timeout=15000
    )

    # Reload page
    page.reload()

    # Check if history loaded
    expect(page.locator(".message.user-msg .message-content").last).to_have_text(
        msg_text, timeout=10000
    )


def test_confirmation_ui(page: Page):
    page.goto("http://localhost:8081")

    # Ask to create a calendar event which requires confirmation
    msg_text = "Create a calendar event tomorrow at 10am for Project Review."
    user_input = page.locator("#user-input")
    user_input.fill(msg_text)
    page.locator("#send-btn").click()

    # Wait for the confirmation card to appear
    confirmation_card = page.locator(".confirmation-card")
    expect(confirmation_card).to_be_visible(timeout=20000)

    # Verify buttons
    allow_btn = page.locator(".confirmation-card .action-btn:has-text('Allow')")
    reject_btn = page.locator(".confirmation-card .danger-btn:has-text('Reject')")

    expect(allow_btn).to_be_visible()
    expect(reject_btn).to_be_visible()

    # Reject the action
    reject_btn.click()

    # Check for cancellation message
    system_msgs = page.locator(".message.system-msg .message-content")
    # Should see a new message appended
    expect(system_msgs).to_have_count(3, timeout=20000)
