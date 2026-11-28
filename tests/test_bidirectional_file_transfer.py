import base64
import json
import subprocess
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

import backend.main as main_module
from backend.agent.capability_router import CapabilityRouter
from backend.agent.personality import SYSTEM_PROMPT
from backend.devices.relay import device_relay
from backend.tools.execution import ExecutionContext
from backend.tools.file_transfer import transfer_store
from backend.tools.filesystem_read import (
    GrabFileTool,
    ListDirectoryTool,
    SearchFilesTool,
)
from scripts import device_worker

ROOT = Path(__file__).resolve().parent.parent
client = TestClient(main_module.app)

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _mock_completion(content=None, tool_calls=None):
    comp = MagicMock()
    choice = MagicMock()
    msg = MagicMock()
    msg.content = content
    msg.tool_calls = tool_calls
    choice.message = msg
    comp.choices = [choice]
    comp.usage = None
    return comp


def _mock_tool_call(tc_id: str, name: str, arguments: dict):
    tc = MagicMock()
    tc.id = tc_id
    tc.function = MagicMock()
    tc.function.name = name
    tc.function.arguments = json.dumps(arguments)
    return tc


def _start_worker(
    device_id: str, worker_root: Path, headers: dict[str, str] | None = None
):
    stop_event = threading.Event()
    ready_event = threading.Event()

    def _runner():
        with client.websocket_connect(
            f"/ws/device/{device_id}", headers=headers or {}
        ) as ws:
            ready_event.set()
            while not stop_event.is_set():
                try:
                    msg = ws.receive_json()
                except Exception:
                    break
                reply = device_worker.handle_relay_message(msg, root=worker_root)
                if reply is not None:
                    ws.send_json(reply)

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    assert ready_event.wait(timeout=5.0)
    return stop_event, thread


def test_worker_path_normalization_heavy_dir_skip_and_fuzzy_search(tmp_path):
    mac_root = tmp_path / "mac_home"
    mac_root.mkdir()
    (mac_root / "Desktop").mkdir()
    (mac_root / "Desktop" / "day_8.png").write_bytes(PNG_BYTES)
    (mac_root / "Downloads").mkdir()
    (mac_root / "Downloads" / "day8.png").write_bytes(PNG_BYTES)
    (mac_root / "Day 8.png").write_bytes(PNG_BYTES)

    # Heavy directories that MUST be skipped cleanly
    for heavy_dir in (
        "Library",
        ".venv",
        "venv",
        "node_modules",
        ".git",
        "__pycache__",
        ".Trash",
        ".cache",
        "Applications",
    ):
        d = mac_root / heavy_dir
        d.mkdir()
        (d / "day 8.png").write_bytes(PNG_BYTES)

    # Normalizing '/', '', '~', '~/', None -> '.' works on list & search
    for raw_root_path in ("/", "", "~", "~/", None):
        entries = device_worker.execute_device_action(
            "list_directory", {"path": raw_root_path}, root=mac_root
        )
        names = {e["name"] for e in entries}
        assert "Desktop" in names

        found = device_worker.execute_device_action(
            "search_files",
            {"directory": raw_root_path, "query": "day 8.png"},
            root=mac_root,
        )
        matched = sorted(found["results"])
        assert matched == sorted(
            [
                "Day 8.png",
                str(Path("Desktop") / "day_8.png"),
                str(Path("Downloads") / "day8.png"),
            ]
        )
        # Ensure nothing from skipped dirs appears
        assert not any(
            heavy in path_item
            for path_item in matched
            for heavy in ("Library", "node_modules", ".venv", ".Trash", "Applications")
        )

    # Tilde subpath '~/Desktop' also works seamlessly
    desktop_entries = device_worker.execute_device_action(
        "list_directory", {"path": "~/Desktop"}, root=mac_root
    )
    assert [e["name"] for e in desktop_entries] == ["day_8.png"]

    # Remote ListDirectoryTool / SearchFilesTool normalize '/', '~', None cleanly via relay
    stop_ev, thread = _start_worker("mac", mac_root)
    try:
        ctx = ExecutionContext(tool_call_id="tc-norm", is_confirmed=True)
        for p in ("/", "~", None):
            ls_res = ListDirectoryTool().execute(ctx, path=p, target_device="mac")
            assert any(e["name"] == "Desktop" for e in ls_res)
            sr_res = SearchFilesTool().execute(
                ctx, directory=p, query="day 8.png", target_device="mac"
            )
            assert len(sr_res["results"]) == 3
    finally:
        stop_ev.set()
        device_relay.reset()
        thread.join(timeout=2.0)


def test_worker_fetch_file_limits_and_binary_write(tmp_path):
    mac_root = tmp_path / "mac_home"
    mac_root.mkdir()
    img_path = mac_root / "Desktop" / "shot.png"
    img_path.parent.mkdir()
    img_path.write_bytes(PNG_BYTES)
    (mac_root / ".env").write_text("SECRET=1", encoding="utf-8")

    for action_name in ("fetch_file", "grab_file"):
        fetched = device_worker.execute_device_action(
            action_name, {"path": "Desktop/shot.png"}, root=mac_root
        )
        assert fetched["filename"] == "shot.png"
        assert fetched["mime_type"] == "image/png"
        assert fetched["size_bytes"] == len(PNG_BYTES)
        assert base64.b64decode(fetched["content_base64"]) == PNG_BYTES

    # Reject > 15 MB fetch
    oversized = mac_root / "big.bin"
    oversized.write_bytes(b"\x00" * (15 * 1024 * 1024 + 1))
    with pytest.raises(device_worker.DeviceWorkerError) as exc_big:
        device_worker.execute_device_action(
            "fetch_file", {"path": "big.bin"}, root=mac_root
        )
    assert exc_big.value.code == "file_too_large"

    # Reject sensitive file fetch
    with pytest.raises(device_worker.DeviceWorkerError) as exc_sens:
        device_worker.execute_device_action(
            "fetch_file", {"path": ".env"}, root=mac_root
        )
    assert exc_sens.value.code == "permission_denied"
    assert GrabFileTool().name == "grab_file"

    # write_binary_file writes safely inside Downloads
    write_res = device_worker.execute_device_action(
        "write_binary_file",
        {
            "filename": "phone_upload.png",
            "destination_dir": "Downloads",
            "content_base64": base64.b64encode(PNG_BYTES).decode("ascii"),
        },
        root=mac_root,
    )
    assert write_res["filename"] == "phone_upload.png"
    assert (mac_root / "Downloads" / "phone_upload.png").read_bytes() == PNG_BYTES


def test_grab_file_tool_chat_attachment_and_authenticated_download(
    monkeypatch, tmp_path
):
    transfer_store.clear()
    monkeypatch.setenv("PIXIE_TRANSFER_DIR", str(tmp_path / "transfers"))
    monkeypatch.setenv("PIXIE_API_TOKEN", "transfer-api-token")
    monkeypatch.setenv("PIXIE_PASSCODE", "pin-4455")

    mac_root = tmp_path / "mac_home"
    (mac_root / "Desktop").mkdir(parents=True)
    (mac_root / "Desktop" / "day_8.png").write_bytes(PNG_BYTES)

    headers = {"Authorization": "Bearer transfer-api-token"}
    sid = client.post("/sessions", json={"title": "Grab Test"}, headers=headers).json()[
        "id"
    ]
    agent = main_module.session_manager.get_session(sid)
    agent.governor.tpm_limit = 1000000
    agent.client.chat.completions.create = AsyncMock(
        side_effect=[
            _mock_completion(
                tool_calls=[
                    _mock_tool_call(
                        "tc-grab-1",
                        "grab_file",
                        {"path": "day 8.png", "device_id": "my mac"},
                    )
                ]
            ),
            _mock_completion(content="Grabbed day_8.png from your Mac."),
        ]
    )

    stop_ev, thread = _start_worker("mac", mac_root, headers=headers)
    try:
        # 1. Passcode challenge triggers cleanly before grab_file executes
        r1 = client.post(
            "/chat",
            json={"message": "grab day 8.png from my Mac", "session_id": sid},
            headers=headers,
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["action_required"] == "PASSCODE_REQUIRED"

        # 2. Unlock executes grab_file (auto-search finds Desktop/day_8.png) and returns attachment!
        u1 = client.post(
            "/api/storage/unlock",
            json={
                "passcode": "pin-4455",
                "challenge_id": d1["challenge_id"],
                "session_id": sid,
            },
            headers=headers,
        )
        assert u1.status_code == 200
        body = u1.json()
        assert body["attachments"] and len(body["attachments"]) == 1
        att = body["attachments"][0]
        assert att["filename"] == "day_8.png"
        assert att["mime_type"] == "image/png"
        assert att["size_bytes"] == len(PNG_BYTES)
        assert att["download_url"] == f"/files/transfer/{att['id']}"

        # 3. GET /files/transfer/{id} enforces PIXIE_API_TOKEN or signed query token
        unauth_res = client.get(att["download_url"])
        assert unauth_res.status_code == 401

        bearer_res = client.get(att["download_url"], headers=headers)
        assert bearer_res.status_code == 200
        assert bearer_res.content == PNG_BYTES
        assert bearer_res.headers["content-type"].startswith("image/png")
        assert (
            'attachment; filename="day_8.png"'
            in bearer_res.headers["content-disposition"]
        )

        signed_inline = client.get(
            f"{att['download_url']}?inline=1&token={att['token']}"
        )
        assert signed_inline.status_code == 200
        assert signed_inline.content == PNG_BYTES
        assert (
            'inline; filename="day_8.png"'
            in signed_inline.headers["content-disposition"]
        )
    finally:
        stop_ev.set()
        device_relay.reset()
        thread.join(timeout=2.0)
        transfer_store.clear()


def test_upload_to_device_endpoint_multipart_binary(monkeypatch, tmp_path):
    monkeypatch.setenv("PIXIE_API_TOKEN", "upload-secret")
    mac_root = tmp_path / "mac_home"
    mac_root.mkdir()
    headers = {"Authorization": "Bearer upload-secret"}

    # Offline Mac -> returns 503 clearly
    offline_res = client.post(
        "/files/upload-to-device",
        files={"file": ("photo.png", PNG_BYTES, "image/png")},
        data={"target_device": "mac", "destination_dir": "Downloads"},
        headers=headers,
    )
    assert offline_res.status_code == 503

    stop_ev, thread = _start_worker("mac", mac_root, headers=headers)
    try:
        ok_res = client.post(
            "/files/upload-to-device",
            files={"file": ("receipt.pdf", b"%PDF-1.4\nhello", "application/pdf")},
            data={"target_device": "MacBook Air", "destination_dir": "Downloads"},
            headers=headers,
        )
        assert ok_res.status_code == 200
        info = ok_res.json()
        assert info["status"] == "uploaded"
        assert info["device"] == "mac"
        assert info["filename"] == "receipt.pdf"
        assert (
            mac_root / "Downloads" / "receipt.pdf"
        ).read_bytes() == b"%PDF-1.4\nhello"

        # Sensitive filename rejected with 403
        sens_res = client.post(
            "/files/upload-to-device",
            files={"file": (".env", b"KEY=1", "text/plain")},
            data={"target_device": "mac", "destination_dir": "Downloads"},
            headers=headers,
        )
        assert sens_res.status_code == 403
    finally:
        stop_ev.set()
        device_relay.reset()
        thread.join(timeout=2.0)


def test_system_prompt_tool_dedup_and_capability_router(monkeypatch, tmp_path):
    assert "grab_file" in SYSTEM_PROMPT
    assert "read_file" in SYSTEM_PROMPT

    router = CapabilityRouter()
    assert router.is_tool_allowed("grab_file", {"filesystem"}) is True
    assert "filesystem" in router.route(
        [{"role": "user", "content": "grab day 8.png from my Mac"}]
    )

    # Verify loop deduplication prevents repeating identical tool calls in the same turn
    monkeypatch.setenv("PIXIE_ALLOWED_FS_ROOT", str(tmp_path))
    monkeypatch.delenv("PIXIE_PASSCODE_HASH", raising=False)
    monkeypatch.delenv("PIXIE_PASSCODE", raising=False)
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")

    sid = client.post("/sessions", json={"title": "Dedup Test"}).json()["id"]
    agent = main_module.session_manager.get_session(sid)
    agent.governor.tpm_limit = 1000000
    orig_exec = agent.tool_registry.execute_tool
    exec_count = {"n": 0}

    def _counting_exec(*args, **kwargs):
        exec_count["n"] += 1
        return orig_exec(*args, **kwargs)

    agent.tool_registry.execute_tool = _counting_exec
    agent.client.chat.completions.create = AsyncMock(
        side_effect=[
            _mock_completion(
                tool_calls=[
                    _mock_tool_call(
                        "tc-1", "search_files", {"path": ".", "query": "notes"}
                    )
                ]
            ),
            _mock_completion(
                tool_calls=[
                    _mock_tool_call(
                        "tc-2", "search_files", {"path": ".", "query": "notes"}
                    )
                ]
            ),
            _mock_completion(content="Found notes.txt."),
        ]
    )

    chat_res = client.post("/chat", json={"message": "search notes", "session_id": sid})
    assert chat_res.status_code == 200
    assert chat_res.json()["response"] == "Found notes.txt."
    assert exec_count["n"] == 1


def test_frontend_attachments_preview_download_and_paperclip_upload():
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    css = (ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    assert 'id="attach-file-btn"' in html
    assert 'id="file-upload-input"' in html
    assert ".attachment-preview-img" in css
    assert ".attachment-download-btn" in css

    node_script = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function makeElement(tag = 'div', id = '') {
    let _innerHTML = '';
    const classes = new Set();
    const el = {
        tagName: tag.toUpperCase(),
        id,
        value: '',
        textContent: '',
        src: '',
        href: '',
        download: '',
        target: '',
        alt: '',
        loading: '',
        style: { setProperty(k, v) { this[k] = v; } },
        attrs: {},
        dataset: {},
        listeners: {},
        children: [],
        parentNode: null,
        scrollTop: 0,
        scrollHeight: 0,
        disabled: false,
        clicked: false,
        files: [],
        classList: {
            add(...n) { n.forEach((x) => classes.add(x)); },
            remove(...n) { n.forEach((x) => classes.delete(x)); },
            toggle(x) { classes.has(x) ? classes.delete(x) : classes.add(x); },
            contains(x) { return classes.has(x); },
        },
        setAttribute(k, v) { this.attrs[k] = String(v); },
        getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
        removeAttribute(k) { delete this.attrs[k]; },
        appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
        prepend(c) { c.parentNode = this; this.children.unshift(c); return c; },
        remove() { if (this.parentNode) this.parentNode.children = this.parentNode.children.filter((x) => x !== this); },
        get firstChild() { return this.children[0] || null; },
        get firstElementChild() { return this.children[0] || null; },
        querySelector(sel) {
            const cls = sel.startsWith('.') ? sel.slice(1) : null;
            for (const c of this.children) {
                if (cls && c.classList.contains(cls)) return c;
                if (sel.startsWith('#') && c.id === sel.slice(1)) return c;
                const nested = c.querySelector(sel);
                if (nested) return nested;
            }
            return null;
        },
        addEventListener(type, fn) {
            this.listeners[type] = this.listeners[type] || [];
            this.listeners[type].push(fn);
        },
        click() { this.clicked = true; },
        focus() {},
        set innerHTML(v) { _innerHTML = String(v); this.children = []; },
        get innerHTML() { return _innerHTML; },
    };
    return el;
}

const elements = {};
function reg(id, tag = 'div') {
    if (!elements[id]) elements[id] = makeElement(tag, id);
    return elements[id];
}
const chatBox = reg('chat-box', 'main');
const uploadCalls = [];
const downloadUrls = [];

class FakeFormData {
    constructor() { this.entries = []; }
    append(k, v, name) { this.entries.push([k, v, name]); }
}

const fakeFetch = (url, options = {}) => {
    const u = String(url);
    if (u.includes('/files/transfer/t-img')) {
        downloadUrls.push(u);
        return Promise.resolve({
            ok: true,
            status: 200,
            headers: new Headers(),
            blob: async () => new Blob(['pngbytes'], { type: 'image/png' }),
        });
    }
    if (u.endsWith('/files/upload-to-device')) {
        uploadCalls.push({ url: u, options });
        return Promise.resolve({
            ok: true,
            status: 200,
            headers: new Headers(),
            json: async () => ({
                status: 'uploaded',
                device: 'mac',
                filename: 'phone.jpg',
                destination_dir: 'Downloads',
                size_bytes: 2048,
            }),
        });
    }
    return Promise.resolve({
        ok: true,
        status: 200,
        headers: new Headers(),
        json: async () => ([]),
    });
};

const FakeURL = Object.assign(URL, {
    createObjectURL: () => 'blob:mock-1',
    revokeObjectURL: () => {},
});

const context = {
    console,
    setTimeout,
    clearTimeout,
    setInterval: () => 0,
    clearInterval: () => {},
    requestAnimationFrame: (fn) => fn(),
    URL: FakeURL,
    Blob,
    Headers,
    AbortController,
    FormData: FakeFormData,
    Audio: class { play() { return Promise.resolve(); } pause() {} },
    fetch: fakeFetch,
    localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
    sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
    navigator: { userAgent: 'Mozilla/5.0' },
    document: {
        readyState: 'complete',
        documentElement: makeElement('html'),
        body: makeElement('body'),
        getElementById: (id) => reg(id),
        querySelector: () => makeElement('div'),
        createElement: (tag) => makeElement(tag),
        addEventListener: () => {},
        removeEventListener: () => {},
    },
    window: {
        location: { protocol: 'http:', hostname: '127.0.0.1', origin: 'http://127.0.0.1:8000', port: '8000' },
        isSecureContext: false,
        addEventListener: () => {},
        removeEventListener: () => {},
    },
};

vm.createContext(context);
vm.runInContext(fs.readFileSync('frontend/app.js', 'utf8'), context);

(async () => {
    // 1. Render image + non-image attachments and trigger download
    chatBox.innerHTML = '';
    context.handleAssistantResponsePayload({
        response: 'Here is day_8.png.',
        attachments: [
            {
                id: 't-img',
                filename: 'day_8.png',
                mime_type: 'image/png',
                size_bytes: 4096,
                download_url: '/files/transfer/t-img',
                token: 'sig1',
            },
            {
                id: 't-pdf',
                filename: 'report.pdf',
                mime_type: 'application/pdf',
                size_bytes: 102400,
                download_url: '/files/transfer/t-pdf',
                token: 'sig2',
            },
        ],
    });
    const imgEl = chatBox.querySelector('.attachment-preview-img');
    assert.ok(imgEl, 'Expected inline image preview');
    const dlBtn = chatBox.querySelector('.attachment-download-btn');
    assert.equal(dlBtn.textContent, 'Download / Save to Phone');
    await dlBtn.listeners.click[0]();
    assert.ok(downloadUrls.some((u) => u.endsWith('/files/transfer/t-img')));

    // 2. Paperclip upload sends FormData to /files/upload-to-device and confirms ~/Downloads
    const fakeFile = { name: 'phone.jpg', size: 2048 };
    await context.uploadSelectedFileToMac(fakeFile);
    assert.equal(uploadCalls.length, 1);
    const entries = uploadCalls[0].options.body.entries;
    assert.ok(entries.some(([k, v]) => k === 'target_device' && v === 'mac'));
    assert.ok(entries.some(([k, v]) => k === 'destination_dir' && v === 'Downloads'));
    assert.ok(chatBox.children.some((c) => c.children[0].textContent.includes('~/Downloads')));
})().catch((err) => {
    console.error(err);
    process.exit(1);
});
"""
    proc = subprocess.run(
        ["node", "-e", node_script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Frontend attachment VM test failed:\n{proc.stderr}\n{proc.stdout}"
    )
