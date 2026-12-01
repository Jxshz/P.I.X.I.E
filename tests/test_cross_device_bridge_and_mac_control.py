import base64
import hashlib
import json
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import backend.main as main_module
from backend.agent.capability_router import CapabilityRouter
from backend.devices.relay import device_relay
from backend.tools.device_bridge import (
    CHUNK_SIZE_BYTES,
    PushLinkTool,
    SendMediaChunkedTool,
    SyncClipboardTool,
)
from backend.tools.execution import ActionExecutionError, ExecutionContext
from backend.tools.file_transfer import transfer_store
from backend.tools.mac_control import (
    CaptureMacScreenTool,
    MacMediaAndVolumeTool,
    OpenMacAppTool,
    RunMacShortcutTool,
)
from scripts import device_worker

ROOT = Path(__file__).resolve().parent.parent
client = TestClient(main_module.app)


def _start_worker(device_id: str, worker_root: Path):
    stop_event = threading.Event()
    ready_event = threading.Event()
    errors: list[Exception] = []

    def _runner():
        try:
            with client.websocket_connect(f"/ws/device/{device_id}") as ws:
                ready_event.set()
                while not stop_event.is_set():
                    try:
                        msg = ws.receive_json()
                    except Exception:
                        break
                    reply = device_worker.handle_relay_message(
                        msg, root=worker_root, device_id=device_id
                    )
                    if reply is not None:
                        ws.send_json(reply)
        except Exception as exc:
            errors.append(exc)
            ready_event.set()

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    assert ready_event.wait(timeout=5.0)
    return stop_event, thread, errors


def test_part_a_mobile_docked_orb_css_and_resize_snap():
    css = (ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    assert ".assistant-orb-column," in css
    assert ".assistant-orb-column #plasma-orb-container," in css
    assert ".assistant-orb-column #plasma-orb-canvas" in css
    assert "width: 44px !important;" in css
    assert "height: 44px !important;" in css
    assert "min-width: 44px;" in css
    assert "max-width: 44px;" in css
    assert "overflow: visible;" in css
    assert "padding-left: 2px;" in css

    node_script = """
    const assert = require('node:assert/strict');
    const fs = require('node:fs');
    const vm = require('node:vm');

    function makeElement(tag = 'div', id = '') {
        const classes = new Set();
        return {
            tagName: tag.toUpperCase(),
            id,
            value: '',
            textContent: '',
            width: 220,
            height: 220,
            attrs: {},
            dataset: {},
            style: {},
            listeners: {},
            children: [],
            parentNode: null,
            classList: {
                add(...names) { names.forEach(n => classes.add(n)); },
                remove(...names) { names.forEach(n => classes.delete(n)); },
                contains(n) { return classes.has(n); },
                toggle(n, f) {
                    if (f === true) classes.add(n);
                    else if (f === false) classes.delete(n);
                    else if (classes.has(n)) classes.delete(n);
                    else classes.add(n);
                },
            },
            setAttribute(k, v) { this.attrs[k] = String(v); },
            getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
            removeAttribute(k) { delete this.attrs[k]; },
            appendChild(child) {
                if (child.parentNode && Array.isArray(child.parentNode.children)) {
                    child.parentNode.children = child.parentNode.children.filter(c => c !== child);
                }
                child.parentNode = this;
                this.children.push(child);
                return child;
            },
            remove() {
                if (this.parentNode && Array.isArray(this.parentNode.children)) {
                    this.parentNode.children = this.parentNode.children.filter(c => c !== this);
                    this.parentNode = null;
                }
            },
            getContext(kind) {
                if (kind !== '2d') return null;
                return {
                    setTransform() {},
                    clearRect() {},
                    fillRect() {},
                    beginPath() {},
                    arc() {},
                    clip() {},
                    fill() {},
                    stroke() {},
                    moveTo() {},
                    lineTo() {},
                    closePath() {},
                    save() {},
                    restore() {},
                    drawImage() {},
                    createRadialGradient() { return { addColorStop() {} }; },
                };
            },
            querySelector() { return null; },
            querySelectorAll() { return []; },
            addEventListener(type, fn) {
                this.listeners[type] = this.listeners[type] || [];
                this.listeners[type].push(fn);
            },
            getBoundingClientRect() {
                if (this.id === 'plasma-orb-canvas' && vm.runInContext) return { width: 220, height: 220 };
                return { width: 220, height: 220 };
            },
        };
    }

    const els = {};
    function reg(id, tag = 'div') {
        if (!els[id]) els[id] = makeElement(tag, id);
        return els[id];
    }
    reg('chat-box', 'main');
    reg('hero-stage', 'section');
    reg('hero-greeting', 'div');
    reg('initial-greeting', 'div');
    reg('agent-status', 'span');
    reg('agent-status-pill', 'div');
    reg('plasma-orb-container', 'div');
    reg('plasma-orb-canvas', 'canvas');
    reg('user-input', 'input');
    reg('send-btn', 'button');
    reg('mic-btn', 'button');

    els['hero-stage'].appendChild(els['plasma-orb-container']);
    els['hero-stage'].appendChild(els['agent-status-pill']);
    els['hero-stage'].appendChild(els['hero-greeting']);

    const storage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
    const context = {
        console,
        setTimeout,
        clearTimeout,
        setInterval: () => 0,
        clearInterval: () => {},
        requestAnimationFrame: () => 0,
        Headers,
        AbortController,
        fetch: () => Promise.resolve({ ok: true, status: 200, headers: new Headers(), json: async () => [] }),
        localStorage: storage,
        sessionStorage: storage,
        navigator: { userAgent: 'Mozilla/5.0' },
        document: {
            readyState: 'complete',
            body: makeElement('body'),
            getElementById: (id) => reg(id),
            querySelector: () => makeElement('div'),
            createElement: (tag) => makeElement(tag),
            addEventListener: () => {},
            removeEventListener: () => {},
        },
        window: {
            devicePixelRatio: 2,
            location: { protocol: 'http:', hostname: '127.0.0.1', origin: 'http://127.0.0.1:8000', port: '8000' },
            localStorage: storage,
            sessionStorage: storage,
            addEventListener: () => {},
            removeEventListener: () => {},
        },
    };

    vm.createContext(context);
    vm.runInContext(fs.readFileSync('frontend/app.js', 'utf8'), context);

    // Initially centered at 220px * 2dpr = 440
    assert.equal(els['plasma-orb-canvas'].width, 440);
    assert.equal(els['plasma-orb-canvas'].height, 440);

    // First character docks orb and snaps canvas resolution to 44px * 2dpr = 88
    const inputEl = els['user-input'];
    inputEl.value = 'h';
    inputEl.listeners.input[0]();
    assert.equal(vm.runInContext('isOrbDockedLeft', context), true);
    assert.equal(els['plasma-orb-canvas'].width, 88);
    assert.equal(els['plasma-orb-canvas'].height, 88);
    assert.equal(els['plasma-orb-container'].style.transform, '');

    // Clearing input undocks orb and restores 220px * 2dpr = 440
    inputEl.value = '';
    inputEl.listeners.input[0]();
    assert.equal(vm.runInContext('isOrbDockedLeft', context), false);
    assert.equal(els['plasma-orb-canvas'].width, 440);
    assert.equal(els['plasma-orb-canvas'].height, 440);
    """
    proc = subprocess.run(
        ["node", "-e", node_script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node test failed:\n{proc.stderr}\n{proc.stdout}"


def test_worker_device_bridge_and_mac_control_handlers(tmp_path):
    worker_root = tmp_path / "mac_root"
    worker_root.mkdir()

    # 1. push_link on macOS & Android + invalid scheme rejection
    with patch("scripts.device_worker.platform.system", return_value="Darwin"):
        with patch("scripts.device_worker.subprocess.run") as mock_run:
            res = device_worker.execute_device_action(
                "push_link",
                {"url": "https://example.com/article"},
                root=worker_root,
                device_id="mac",
            )
            assert res["status"] == "opened"
            assert res["platform"] == "macos"
            mock_run.assert_called_once_with(
                ["open", "https://example.com/article"], check=True, timeout=10
            )

        with pytest.raises(device_worker.DeviceWorkerError) as exc_info:
            device_worker.execute_device_action(
                "push_link", {"url": "javascript:alert(1)"}, root=worker_root
            )
        assert exc_info.value.code == "invalid_arguments"

    with (
        patch("scripts.device_worker.platform.system", return_value="Linux"),
        patch("scripts.device_worker.is_termux_environment", return_value=True),
        patch("scripts.device_worker.shutil.which", return_value=None),
        patch("scripts.device_worker.subprocess.run") as mock_run,
    ):
        res = device_worker.execute_device_action(
            "push_link",
            {"url": "https://pixie.local"},
            root=worker_root,
            device_id="s24",
        )
        assert res["platform"] == "android"
        mock_run.assert_called_once_with(
            ["am", "start", "-a", "android.intent.action.VIEW", "-d", "https://pixie.local"],
            check=True,
            timeout=10,
        )

    # 2. sync_clipboard read & write
    with patch("scripts.device_worker.platform.system", return_value="Darwin"):
        with patch(
            "scripts.device_worker.subprocess.run",
            return_value=SimpleNamespace(stdout="copied-from-mac"),
        ) as mock_run:
            read_res = device_worker.execute_device_action(
                "sync_clipboard", {"text": None}, root=worker_root
            )
            assert read_res == {
                "mode": "read",
                "text": "copied-from-mac",
                "platform": "macos",
            }
            mock_run.assert_called_once_with(
                ["pbpaste"], capture_output=True, text=True, check=True, timeout=5
            )

        with patch("scripts.device_worker.subprocess.run") as mock_run:
            write_res = device_worker.execute_device_action(
                "sync_clipboard", {"text": "hello mac"}, root=worker_root
            )
            assert write_res["mode"] == "write"
            assert write_res["length"] == 9
            mock_run.assert_called_once_with(
                ["pbcopy"], input="hello mac", text=True, check=True, timeout=5
            )

    # 3. Allowlisted macOS control actions & non-mac guards
    with patch("scripts.device_worker.platform.system", return_value="Darwin"):
        with patch("scripts.device_worker.subprocess.run") as mock_run:
            app_res = device_worker.execute_device_action(
                "open_app", {"app_name": "vscode"}, root=worker_root, device_id="mac"
            )
            assert app_res == {"status": "launched", "app": "Visual Studio Code"}
            mock_run.assert_called_once_with(
                ["open", "-a", "Visual Studio Code"], check=True, timeout=10
            )

        with pytest.raises(device_worker.DeviceWorkerError) as bad_app:
            device_worker.execute_device_action(
                "open_app", {"app_name": "MaliciousApp"}, root=worker_root, device_id="mac"
            )
        assert bad_app.value.code == "permission_denied"

        with patch("scripts.device_worker.subprocess.run") as mock_run:
            vol_res = device_worker.execute_device_action(
                "media_and_volume",
                {"action": "set_volume", "level": 45},
                root=worker_root,
                device_id="mac",
            )
            assert vol_res == {"status": "ok", "action": "set_volume", "level": 45}
            mock_run.assert_called_once_with(
                ["osascript", "-e", "set volume output volume 45"],
                check=True,
                timeout=5,
            )

        with patch(
            "scripts.device_worker.subprocess.run",
            return_value=SimpleNamespace(stdout="Done\n"),
        ) as mock_run:
            sc_res = device_worker.execute_device_action(
                "run_shortcut",
                {"shortcut_name": "Morning Focus"},
                root=worker_root,
                device_id="mac",
            )
            assert sc_res["status"] == "executed"
            assert sc_res["output"] == "Done"
            mock_run.assert_called_once_with(
                ["shortcuts", "run", "Morning Focus"],
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )

        def _fake_screencapture(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"\xff\xd8\xff\xe0FAKEJPEG")
            return SimpleNamespace(returncode=0)

        with patch("scripts.device_worker.subprocess.run", side_effect=_fake_screencapture):
            cap_res = device_worker.execute_device_action(
                "capture_screen", {}, root=worker_root, device_id="mac"
            )
            assert cap_res["mime_type"] == "image/jpeg"
            assert base64.b64decode(cap_res["content_base64"]) == b"\xff\xd8\xff\xe0FAKEJPEG"

        # Non-mac device_id rejected for macOS-only actions
        with pytest.raises(device_worker.DeviceWorkerError) as non_mac_err:
            device_worker.execute_device_action(
                "open_app", {"app_name": "Terminal"}, root=worker_root, device_id="s24"
            )
        assert non_mac_err.value.code == "unsupported_platform"

    # 4. Chunked SHA-256 verification rejects corrupt digest
    bad_payload = b"hello" * 100
    init_res = device_worker.execute_device_action(
        "write_chunk_init",
        {
            "filename": "bad.bin",
            "destination_dir": "Downloads",
            "total_size": len(bad_payload),
            "total_chunks": 1,
            "chunk_size": CHUNK_SIZE_BYTES,
            "sha256": "0" * 64,
        },
        root=worker_root,
    )
    device_worker.execute_device_action(
        "write_chunk_part",
        {
            "transfer_id": init_res["transfer_id"],
            "chunk_index": 0,
            "content_base64": base64.b64encode(bad_payload).decode("ascii"),
        },
        root=worker_root,
    )
    with pytest.raises(device_worker.DeviceWorkerError) as sha_err:
        device_worker.execute_device_action(
            "write_chunk_commit",
            {"transfer_id": init_res["transfer_id"]},
            root=worker_root,
        )
    assert sha_err.value.code == "checksum_mismatch"
    assert not (worker_root / "Downloads" / "bad.bin").exists()


def test_chunked_media_share_endpoint_and_mac_tools_over_websocket(
    tmp_path, monkeypatch
):
    device_relay.reset()
    transfer_store.clear()
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    monkeypatch.delenv("PIXIE_PASSCODE_HASH", raising=False)

    mac_root = tmp_path / "mac"
    s24_root = tmp_path / "s24"
    mac_root.mkdir()
    s24_root.mkdir()

    # Large 600KB video file on s24 (> 2 x 256KB chunks)
    large_video = b"\x00\x00\x00\x18ftypmp42" + (b"PIXIE_VIDEO_FRAME_" * 35000)
    assert len(large_video) > CHUNK_SIZE_BYTES * 2
    (s24_root / "DCIM").mkdir()
    (s24_root / "DCIM" / "clip.mp4").write_bytes(large_video)

    stop_mac, thread_mac, errs_mac = _start_worker("mac", mac_root)
    stop_s24, thread_s24, errs_s24 = _start_worker("s24", s24_root)
    try:
        ctx = ExecutionContext(tool_call_id="test-bridge", is_confirmed=True)

        # 1. Cross-device SendMediaChunkedTool: s24 -> mac in 256KB SHA-256 chunks
        chunk_res = SendMediaChunkedTool().execute(
            ctx,
            target_device="mac",
            source_device="s24",
            file_path="DCIM/clip.mp4",
            destination_dir="Downloads",
        )
        assert chunk_res["chunks"] == 3
        assert chunk_res["chunk_size"] == CHUNK_SIZE_BYTES
        dest_video = mac_root / "Downloads" / "clip.mp4"
        assert dest_video.is_file()
        assert dest_video.read_bytes() == large_video
        assert chunk_res["sha256"] == hashlib.sha256(large_video).hexdigest()

        # 2. PushLinkTool & SyncClipboardTool via mac relay
        with patch("scripts.device_worker.platform.system", return_value="Darwin"):
            with patch("scripts.device_worker.subprocess.run") as mock_run:
                link_res = PushLinkTool().execute(
                    ctx, url="https://github.com/Jxshz/P.I.X.I.E", target_device="mac"
                )
                assert link_res["device"] == "mac"
                mock_run.assert_called_once_with(
                    ["open", "https://github.com/Jxshz/P.I.X.I.E"],
                    check=True,
                    timeout=10,
                )

            with patch("scripts.device_worker.subprocess.run") as mock_run:
                clip_res = SyncClipboardTool().execute(
                    ctx, target_device="mac", text="clipboard sync payload"
                )
                assert clip_res["length"] == len("clipboard sync payload")
                mock_run.assert_called_once_with(
                    ["pbcopy"],
                    input="clipboard sync payload",
                    text=True,
                    check=True,
                    timeout=5,
                )

            # 3. Mac control tools (OpenMacAppTool, MacMediaAndVolumeTool, RunMacShortcutTool, CaptureMacScreenTool)
            with patch(
                "scripts.device_worker.subprocess.run",
                return_value=SimpleNamespace(stdout="Done\n", returncode=0),
            ):
                open_res = OpenMacAppTool().execute(ctx, app_name="Cursor")
                assert open_res["app"] == "Cursor"
                vol_res = MacMediaAndVolumeTool().execute(
                    ctx, action="set_volume", level=60
                )
                assert vol_res["level"] == 60
                sc_res = RunMacShortcutTool().execute(ctx, shortcut_name="Daily Brief")
                assert sc_res["shortcut_name"] == "Daily Brief"
                assert sc_res["result"]["output"] == "Done"

            def _fake_cap(cmd, **kwargs):
                Path(cmd[-1]).write_bytes(b"\xff\xd8\xff\xe0SCREENSHOT")
                return SimpleNamespace(returncode=0)

            with patch("scripts.device_worker.subprocess.run", side_effect=_fake_cap):
                cap_res = CaptureMacScreenTool().execute(ctx)
                assert cap_res["attachment"]["mime_type"] == "image/jpeg"
                assert cap_res["attachment"]["download_url"].startswith("/files/transfer/")

        # 4. POST /api/share with multipart large file + URL forwards to mac in chunks
        shared_bytes = b"PNGDATA_" * 40000  # ~320KB -> 2 chunks
        with patch("scripts.device_worker.platform.system", return_value="Darwin"):
            with patch("scripts.device_worker.subprocess.run") as mock_run:
                share_res = client.post(
                    "/api/share",
                    data={
                        "title": "Shared Media",
                        "url": "https://example.org/watch",
                        "target_device": "mac",
                    },
                    files={"files": ("shared_photo.png", shared_bytes, "image/png")},
                )
                assert share_res.status_code == 200
                body = share_res.json()
                assert body["status"] == "shared"
                assert body["forwarded"] is True
                assert body["url"] == "https://example.org/watch"
                assert body["files"][0]["chunks"] == 2
                assert (
                    body["files"][0]["sha256"]
                    == hashlib.sha256(shared_bytes).hexdigest()
                )
                assert (mac_root / "Downloads" / "shared_photo.png").read_bytes() == shared_bytes
                mock_run.assert_called_once_with(
                    ["open", "https://example.org/watch"], check=True, timeout=10
                )

        # Offline device target queues cleanly
        offline_res = client.post(
            "/api/share",
            json={"url": "https://example.org/offline", "target_device": "s23u"},
        )
        assert offline_res.status_code == 200
        assert offline_res.json()["status"] == "queued"
        assert offline_res.json()["forwarded"] is False

        # Non-allowlisted app rejected by OpenMacAppTool
        with pytest.raises(ActionExecutionError) as exc_app:
            OpenMacAppTool().execute(ctx, app_name="UnknownApp")
        assert exc_app.value.code == "permission_denied"
    finally:
        stop_mac.set()
        stop_s24.set()
        thread_mac.join(timeout=2.0)
        thread_s24.join(timeout=2.0)
        device_relay.reset()
        transfer_store.clear()
        assert errs_mac == []
        assert errs_s24 == []


def test_manifest_share_target_and_capability_router_keywords():
    manifest = json.loads((ROOT / "frontend" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["share_target"]["action"] == "/api/share"
    assert manifest["share_target"]["method"] == "POST"
    assert manifest["share_target"]["enctype"] == "multipart/form-data"

    router = CapabilityRouter()
    for prompt, expected_cap in (
        ("open on mac Cursor", "mac_control"),
        ("launch Spotify", "mac_control"),
        ("set volume to 50", "mac_control"),
        ("mute my laptop", "mac_control"),
        ("what's on my Mac screen? take a screenshot", "mac_control"),
        ("sync clipboard to mac", "device_bridge"),
        ("share link to s24", "device_bridge"),
        ("send video to s23u", "device_bridge"),
        ("send photo from mac", "device_bridge"),
    ):
        caps = router.route([{"role": "user", "content": prompt}])
        assert expected_cap in caps, f"Expected {expected_cap} for prompt {prompt!r}, got {caps}"
