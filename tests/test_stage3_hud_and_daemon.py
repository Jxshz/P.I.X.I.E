import json
import os
import plistlib
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_daemon_scripts_and_plist_valid():
    plist_path = ROOT / "scripts" / "com.pixie.daemon.plist"
    install_sh = ROOT / "scripts" / "install_daemon.sh"
    uninstall_sh = ROOT / "scripts" / "uninstall_daemon.sh"

    assert plist_path.is_file()
    assert install_sh.is_file()
    assert uninstall_sh.is_file()
    assert os.access(install_sh, os.X_OK)
    assert os.access(uninstall_sh, os.X_OK)

    plist_data = plistlib.loads(plist_path.read_bytes())
    assert plist_data["Label"] == "com.pixie.daemon"
    assert plist_data["ProcessType"] == "Background"
    assert plist_data["LowPriorityIO"] is True
    assert plist_data["RunAtLoad"] is True
    assert plist_data["KeepAlive"] == {"SuccessfulExit": False}
    args = plist_data["ProgramArguments"]
    assert "uvicorn" in args
    assert "backend.main:app" in args
    assert "--workers" in args
    assert args[args.index("--workers") + 1] == "1"

    bash_check = subprocess.run(
        ["bash", "-n", str(install_sh), str(uninstall_sh)],
        capture_output=True,
        text=True,
    )
    assert bash_check.returncode == 0, bash_check.stderr


def test_tauri_v2_hud_scaffold_complete():
    tauri_dir = ROOT / "src-tauri"
    for rel in (
        "Cargo.toml",
        "build.rs",
        "tauri.conf.json",
        "Info.plist",
        "capabilities/default.json",
        "src/main.rs",
        "src/lib.rs",
        "icons/tray-icon.png",
        "icons/icon.png",
        "icons/icon.icns",
    ):
        assert (tauri_dir / rel).is_file(), f"Missing {rel}"

    conf = json.loads((tauri_dir / "tauri.conf.json").read_text(encoding="utf-8"))
    assert conf["build"]["frontendDist"] == "../frontend"
    win = conf["app"]["windows"][0]
    assert win["width"] == 480
    assert win["height"] == 680
    assert win["resizable"] is True
    assert win["alwaysOnTop"] is True
    assert win["skipTaskbar"] is True
    assert win["visible"] is False
    assert win["decorations"] is False
    assert win["transparent"] is True

    info_plist = plistlib.loads((tauri_dir / "Info.plist").read_bytes())
    assert "NSMicrophoneUsageDescription" in info_plist
    assert "NSSpeechRecognitionUsageDescription" in info_plist

    lib_rs = (tauri_dir / "src" / "lib.rs").read_text(encoding="utf-8")
    assert ".icon_as_template(true)" in lib_rs
    assert "Toggle P.I.X.I.E. (⌥Space)" in lib_rs
    assert "Emergency Kill Switch" in lib_rs
    assert '"Quit"' in lib_rs
    assert "Modifiers::ALT" in lib_rs
    assert "Code::Space" in lib_rs
    assert "WindowEvent::Focused(false)" in lib_rs
    assert "state.pinned" in lib_rs


def test_frontend_hud_kill_switch_and_shortcuts():
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    css = (ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    js = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")

    assert 'id="kill-switch-btn"' in html
    assert 'id="kill-switch-label"' in html
    assert ".kill-switch-pill" in css
    assert "tauri.localhost" in js
    assert "tauri:" in js
    assert "/api/kill-switch" in js
    assert "system_status" in js
    assert "Escape" in js
    assert "e.metaKey || e.ctrlKey" in js
    assert "'k'" in js
