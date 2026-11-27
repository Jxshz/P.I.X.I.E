import json
import os
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_frontend_mobile_and_desktop_endpoint_config():
    js = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    css = (ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")

    # API_BASE configuration, inline connection UI, and no WKWebView-blocked window.prompt()
    assert "window.prompt" not in js
    assert "pixie_server_url" in js
    assert "normalizeServerUrl" in js
    assert "http://127.0.0.1:8000" in js
    assert "navigator.userAgent" in js
    assert "Android" in js
    assert "tauri.localhost" in js
    assert "rewriteUrlBase" in js

    # Connection controls & inline editors reside inside Status/Usage modal & chat banner (not main header bar)
    header_part = html.split("</header>", 1)[0]
    dashboard_part = html.split('id="usage-dashboard"', 1)[1].split("</section>", 1)[0]
    assert 'id="connection-target"' not in header_part
    assert 'id="edit-server-btn"' not in header_part
    assert 'id="connection-banner"' in html
    assert 'id="connection-banner-input"' in html
    assert 'id="connection-banner-save"' in html
    assert 'id="connection-target"' in dashboard_part
    assert 'id="token-status-label"' in dashboard_part
    assert 'id="edit-server-btn"' in dashboard_part
    assert 'id="edit-token-btn"' in dashboard_part
    assert 'id="reset-connection-btn"' in dashboard_part
    assert 'id="connection-editor"' in dashboard_part
    assert 'id="connection-editor-input"' in dashboard_part
    assert 'id="connection-editor-save"' in dashboard_part
    assert 'id="connection-editor-cancel"' in dashboard_part
    assert ".connection-action-btn" in css
    assert ".connection-banner" in css
    assert ".connection-editor" in css


def test_tauri_android_compatibility_and_manifest_scaffold():
    conf = json.loads(
        (ROOT / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8")
    )
    assert conf["bundle"]["android"]["minSdkVersion"] >= 24
    assert "http: https:" in conf["app"]["security"]["csp"]
    win = conf["app"]["windows"][0]
    assert win["width"] == 480
    assert win["height"] == 680

    cargo_toml = (ROOT / "src-tauri" / "Cargo.toml").read_text(encoding="utf-8")
    assert 'target_os = "android"' in cargo_toml

    lib_rs = (ROOT / "src-tauri" / "src" / "lib.rs").read_text(encoding="utf-8")
    assert 'target_os = "android"' in lib_rs

    assist_xml = ROOT / "scripts" / "android" / "AndroidManifest.assist.xml"
    setup_sh = ROOT / "scripts" / "android" / "setup_android_assistant.sh"
    assert assist_xml.is_file()
    assert setup_sh.is_file()
    assert os.access(setup_sh, os.X_OK)

    xml_text = assist_xml.read_text(encoding="utf-8")
    assert "android.permission.INTERNET" in xml_text
    assert "android.permission.RECORD_AUDIO" in xml_text
    assert "android.intent.action.ASSIST" in xml_text
    assert "android.intent.category.DEFAULT" in xml_text

    # Syntax checks for shell script and XML
    assert subprocess.run(["bash", "-n", str(setup_sh)], check=False).returncode == 0
    if subprocess.run(["which", "xmllint"], capture_output=True).returncode == 0:
        assert (
            subprocess.run(
                ["xmllint", "--noout", str(assist_xml)], check=False
            ).returncode
            == 0
        )


def test_setup_android_assistant_injects_idempotently(tmp_path):
    setup_sh = ROOT / "scripts" / "android" / "setup_android_assistant.sh"
    sample_manifest = tmp_path / "AndroidManifest.xml"
    sample_manifest.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<manifest xmlns:android="http://schemas.android.com/apk/res/android">\n'
        "    <application>\n"
        '        <activity android:name=".MainActivity" android:exported="true">\n'
        "            <intent-filter>\n"
        '                <action android:name="android.intent.action.MAIN" />\n'
        '                <category android:name="android.intent.category.LAUNCHER" />\n'
        "            </intent-filter>\n"
        "        </activity>\n"
        "    </application>\n"
        "</manifest>\n",
        encoding="utf-8",
    )

    # Run twice to verify idempotency
    for _ in range(2):
        res = subprocess.run(
            ["bash", str(setup_sh), str(sample_manifest)],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr

    ns = "{http://schemas.android.com/apk/res/android}"
    root = ET.parse(sample_manifest).getroot()
    perms = [p.attrib.get(f"{ns}name") for p in root.findall("uses-permission")]
    assert perms.count("android.permission.INTERNET") == 1
    assert perms.count("android.permission.RECORD_AUDIO") == 1

    activity = root.find("application/activity")
    assert activity is not None
    assist_filters = [
        flt
        for flt in activity.findall("intent-filter")
        if any(
            a.attrib.get(f"{ns}name") == "android.intent.action.ASSIST"
            for a in flt.findall("action")
        )
        and any(
            c.attrib.get(f"{ns}name") == "android.intent.category.DEFAULT"
            for c in flt.findall("category")
        )
    ]
    assert len(assist_filters) == 1


def test_env_example_documents_tailscale_settings():
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "PIXIE_HOST" in env_example
    assert "PIXIE_API_TOKEN" in env_example
    assert "PIXIE_ALLOWED_ORIGINS" in env_example
    assert "http://tauri.localhost" in env_example
    assert "https://tauri.localhost" in env_example
    assert "100." in env_example
