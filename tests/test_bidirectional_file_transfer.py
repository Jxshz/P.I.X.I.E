import base64
import json
import os
import subprocess
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

import backend.main as main_module
from backend.agent.capability_router import CapabilityRouter
from backend.agent.personality import SYSTEM_PROMPT
from backend.devices.relay import device_relay, normalize_remote_storage_path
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
        listing = device_worker.execute_device_action(
            "list_directory", {"path": raw_root_path}, root=mac_root
        )
        names = {e["name"] for e in listing["entries"]}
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
    desktop_listing = device_worker.execute_device_action(
        "list_directory", {"path": "~/Desktop"}, root=mac_root
    )
    assert [e["name"] for e in desktop_listing["entries"]] == ["day_8.png"]

    # Remote ListDirectoryTool / SearchFilesTool normalize '/', '~', None cleanly via relay
    stop_ev, thread = _start_worker("mac", mac_root)
    try:
        ctx = ExecutionContext(tool_call_id="tc-norm", is_confirmed=True)
        for p in ("/", "~", None):
            ls_res = ListDirectoryTool().execute(ctx, path=p, target_device="mac")
            assert any(e["name"] == "Desktop" for e in ls_res["entries"])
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


def test_strip_worker_root_prefix_phone_and_mac_paths(tmp_path):
    assert (
        normalize_remote_storage_path("/storage/emulated/0/DCIM/Camera")
        == "DCIM/Camera"
    )
    assert normalize_remote_storage_path("/storage/emulated/0/") == "."
    assert normalize_remote_storage_path("/storage/emulated/0") == "."
    assert normalize_remote_storage_path("/sdcard/Download/pic.jpg") == "Download/pic.jpg"
    assert normalize_remote_storage_path("/Users/novus/Desktop") == "Desktop"
    assert normalize_remote_storage_path("/Users/novus/") == "."
    assert normalize_remote_storage_path("/etc/passwd") == "/etc/passwd"

    s24_root = tmp_path / "s24_storage"
    camera_dir = s24_root / "DCIM" / "Camera"
    camera_dir.mkdir(parents=True)
    (camera_dir / "IMG_20261129.jpg").write_bytes(PNG_BYTES)

    assert (
        device_worker.normalize_worker_path(
            "/storage/emulated/0/DCIM/Camera", root=s24_root
        )
        == "DCIM/Camera"
    )
    assert (
        device_worker.normalize_worker_path("/storage/emulated/0/", root=s24_root)
        == "."
    )
    assert (
        device_worker.normalize_worker_path("/Users/novus/Desktop", root=s24_root)
        == "Desktop"
    )
    assert (
        device_worker.normalize_worker_path(
            str(s24_root / "DCIM" / "Camera"), root=s24_root
        )
        == "DCIM/Camera"
    )
    # Different user's /Users/<other> stays rejected when root itself is /Users/novus
    assert (
        device_worker.normalize_worker_path(
            "/Users/other/secret.txt", root=Path("/Users/novus")
        )
        == "/Users/other/secret.txt"
    )
    with pytest.raises(device_worker.DeviceWorkerError) as exc_etc:
        device_worker.resolve_and_validate_path("/etc/passwd", root=s24_root)
    assert exc_etc.value.code == "permission_denied"
    with pytest.raises(device_worker.DeviceWorkerError) as exc_trav:
        device_worker.resolve_and_validate_path(
            "/storage/emulated/0/../etc/passwd", root=s24_root
        )
    assert exc_trav.value.code == "permission_denied"

    stop_ev, thread = _start_worker("s24", s24_root)
    try:
        ctx = ExecutionContext(tool_call_id="tc-s24-abs", is_confirmed=True)
        res = ListDirectoryTool().execute(
            ctx, path="/storage/emulated/0/DCIM/Camera", target_device="s24"
        )
        assert res["total_count"] == 1
        assert res["truncated"] is False
        assert [e["name"] for e in res["entries"]] == ["IMG_20261129.jpg"]
    finally:
        stop_ev.set()
        device_relay.reset()
        thread.join(timeout=2.0)


def test_list_directory_caps_dcim_camera_and_prevents_groq_rate_limit(
    monkeypatch, tmp_path
):
    monkeypatch.delenv("PIXIE_PASSCODE_HASH", raising=False)
    monkeypatch.delenv("PIXIE_PASSCODE", raising=False)

    s24_root = tmp_path / "s24_huge"
    camera_dir = s24_root / "DCIM" / "Camera"
    camera_dir.mkdir(parents=True)

    base_ts = 1_700_000_000
    for idx in range(1500):
        photo = camera_dir / f"PXL_{idx:04d}.jpg"
        photo.write_bytes(PNG_BYTES)
        os.utime(photo, (base_ts + idx * 5, base_ts + idx * 5))

    # Direct worker list_directory sorts newest first and caps to 25 items
    listing = device_worker.execute_device_action(
        "list_directory", {"path": "/storage/emulated/0/DCIM/Camera"}, root=s24_root
    )
    assert listing["total_count"] == 1500
    assert listing["truncated"] is True
    assert len(listing["entries"]) == 25
    assert listing["entries"][0]["name"] == "PXL_1499.jpg"
    assert listing["entries"][24]["name"] == "PXL_1475.jpg"

    # End-to-end /chat with default 8000 TPM TokenGovernor succeeds without rate limit error
    sid = client.post("/sessions", json={"title": "Huge Camera"}).json()["id"]
    agent = main_module.session_manager.get_session(sid)
    assert agent.governor.tpm_limit == 8000
    agent.client.chat.completions.create = AsyncMock(
        side_effect=[
            _mock_completion(
                tool_calls=[
                    _mock_tool_call(
                        "tc-cam-ls",
                        "list_directory",
                        {
                            "path": "/storage/emulated/0/DCIM/Camera",
                            "target_device": "s24",
                        },
                    )
                ]
            ),
            _mock_completion(content="Your newest camera photo is PXL_1499.jpg."),
        ]
    )

    stop_ev, thread = _start_worker("s24", s24_root)
    try:
        r = client.post(
            "/chat",
            json={
                "message": "What is in DCIM/Camera on my S24?",
                "session_id": sid,
            },
        )
        assert r.status_code == 200
        assert "PXL_1499.jpg" in r.json()["response"]
    finally:
        stop_ev.set()
        device_relay.reset()
        thread.join(timeout=2.0)


def test_grab_latest_photo_and_most_recent_file_directly(monkeypatch, tmp_path):
    transfer_store.clear()
    monkeypatch.setenv("PIXIE_TRANSFER_DIR", str(tmp_path / "transfers"))
    monkeypatch.delenv("PIXIE_PASSCODE_HASH", raising=False)
    monkeypatch.delenv("PIXIE_PASSCODE", raising=False)

    s24_root = tmp_path / "s24_latest"
    camera_dir = s24_root / "DCIM" / "Camera"
    camera_dir.mkdir(parents=True)

    base_ts = 1_700_100_000
    for idx in range(200):
        img = camera_dir / f"IMG_{idx:04d}.jpg"
        img.write_bytes(PNG_BYTES + f"-{idx}".encode())
        os.utime(img, (base_ts + idx * 10, base_ts + idx * 10))

    # Add a newer non-photo text file so pattern='photo' specifically selects IMG_0199.jpg
    note = camera_dir / "camera_notes.txt"
    note.write_text("latest non-photo", encoding="utf-8")
    os.utime(note, (base_ts + 5000, base_ts + 5000))

    # Add a screenshot in Desktop on Mac
    mac_root = tmp_path / "mac_latest"
    desktop = mac_root / "Desktop"
    desktop.mkdir(parents=True)
    older_shot = desktop / "Screenshot_old.png"
    newer_shot = desktop / "Screenshot_new.png"
    older_shot.write_bytes(PNG_BYTES + b"old")
    newer_shot.write_bytes(PNG_BYTES + b"new")
    os.utime(older_shot, (base_ts + 100, base_ts + 100))
    os.utime(newer_shot, (base_ts + 200, base_ts + 200))

    stop_s24, thread_s24 = _start_worker("s24", s24_root)
    stop_mac, thread_mac = _start_worker("mac", mac_root)
    try:
        ctx = ExecutionContext(tool_call_id="tc-latest", is_confirmed=True)

        # 1. Grab latest photo from absolute /storage/emulated/0/DCIM/Camera
        photo_res = GrabFileTool().execute(
            ctx,
            path="/storage/emulated/0/DCIM/Camera",
            latest=True,
            pattern="photo",
            target_device="s24",
        )
        assert photo_res["attachment"]["filename"] == "IMG_0199.jpg"
        assert photo_res["source_path"] == str(Path("DCIM") / "Camera" / "IMG_0199.jpg")

        # 2. Grab most recent file overall in folder (directory path + latest)
        recent_res = GrabFileTool().execute(
            ctx,
            path="/storage/emulated/0/DCIM/Camera",
            target_device="s24",
        )
        assert recent_res["attachment"]["filename"] == "camera_notes.txt"

        # 3. Grab latest matching glob on Mac
        shot_res = GrabFileTool().execute(
            ctx,
            path="/Users/novus/Desktop/Screenshot*.png",
            target_device="mac",
        )
        assert shot_res["attachment"]["filename"] == "Screenshot_new.png"

        # 4. End-to-end chat turn grabs latest photo in ONE tool call (zero directory dump in history)
        sid = client.post("/sessions", json={"title": "Latest Photo"}).json()["id"]
        agent = main_module.session_manager.get_session(sid)
        agent.client.chat.completions.create = AsyncMock(
            side_effect=[
                _mock_completion(
                    tool_calls=[
                        _mock_tool_call(
                            "tc-grab-latest",
                            "grab_file",
                            {
                                "path": "/storage/emulated/0/DCIM/Camera",
                                "latest": True,
                                "pattern": "photo",
                                "target_device": "s24",
                            },
                        )
                    ]
                ),
                _mock_completion(content="Grabbed your latest photo IMG_0199.jpg."),
            ]
        )
        chat_res = client.post(
            "/chat",
            json={
                "message": "Grab the latest photo from DCIM/Camera on my S24",
                "session_id": sid,
            },
        )
        assert chat_res.status_code == 200
        body = chat_res.json()
        assert body["attachments"][0]["filename"] == "IMG_0199.jpg"
        tool_msgs = [m for m in agent.conversation_history if m.get("role") == "tool"]
        assert len(tool_msgs) == 1
        assert "IMG_0000.jpg" not in tool_msgs[0]["content"]
        # 5. Back-compat fallback: if a remote worker returns not_a_file for a folder,
        # GrabFileTool falls back to list_directory + fetch_file on the newest matching entry.
        from unittest.mock import patch

        from backend.tools.execution import ActionExecutionError

        calls: list[str] = []

        def _legacy_relay(ctx_arg, dev_id, action_name, payload_arg, timeout_seconds=30.0):
            calls.append(action_name)
            if action_name == "fetch_file" and payload_arg.get("path") == "DCIM/Camera":
                raise ActionExecutionError("not_a_file", "'DCIM/Camera' is not a file.")
            if action_name == "list_directory":
                return device_worker.execute_device_action("list_directory", payload_arg, root=s24_root)
            return device_worker.execute_device_action(action_name, payload_arg, root=s24_root)

        with patch(
            "backend.tools.filesystem_read.execute_remote_storage_action",
            side_effect=_legacy_relay,
        ):
            legacy_res = GrabFileTool().execute(
                ctx,
                path="/storage/emulated/0/DCIM/Camera",
                latest=True,
                pattern="photo",
                target_device="s24",
            )
        assert calls == ["fetch_file", "list_directory", "fetch_file"]
        assert legacy_res["attachment"]["filename"] == "IMG_0199.jpg"
    finally:
        stop_s24.set()
        stop_mac.set()
        device_relay.reset()
        thread_s24.join(timeout=2.0)
        thread_mac.join(timeout=2.0)
        transfer_store.clear()
