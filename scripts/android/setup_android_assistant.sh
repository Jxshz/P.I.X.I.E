#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
MANIFEST_PATH="${1:-$REPO_ROOT/src-tauri/gen/android/app/src/main/AndroidManifest.xml}"

if [[ ! -f "$MANIFEST_PATH" ]]; then
    echo "Error: AndroidManifest.xml not found at $MANIFEST_PATH" >&2
    echo "Run 'cargo tauri android init' first, then re-run this script." >&2
    exit 1
fi

python3 - "$MANIFEST_PATH" <<'PY'
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ANDROID_NS = "http://schemas.android.com/apk/res/android"
ET.register_namespace("android", ANDROID_NS)

manifest_path = Path(sys.argv[1])
tree = ET.parse(manifest_path)
root = tree.getroot()

required_permissions = (
    "android.permission.INTERNET",
    "android.permission.RECORD_AUDIO",
)

existing_perms = {
    el.attrib.get(f"{{{ANDROID_NS}}}name")
    for el in root.findall("uses-permission")
}

for perm in required_permissions:
    if perm not in existing_perms:
        node = ET.Element("uses-permission")
        node.set(f"{{{ANDROID_NS}}}name", perm)
        root.insert(0, node)

app_el = root.find("application")
if app_el is None:
    raise RuntimeError("Missing <application> element in AndroidManifest.xml")

main_activity = None
for activity in app_el.findall("activity"):
    name = activity.attrib.get(f"{{{ANDROID_NS}}}name", "")
    if name == ".MainActivity" or name.endswith(".MainActivity"):
        main_activity = activity
        break

if main_activity is None:
    activities = app_el.findall("activity")
    if not activities:
        raise RuntimeError("Missing <activity> element in AndroidManifest.xml")
    main_activity = activities[0]

main_activity.set(f"{{{ANDROID_NS}}}exported", "true")

assist_action = "android.intent.action.ASSIST"
default_category = "android.intent.category.DEFAULT"

has_assist_filter = False
for flt in main_activity.findall("intent-filter"):
    actions = {a.attrib.get(f"{{{ANDROID_NS}}}name") for a in flt.findall("action")}
    cats = {c.attrib.get(f"{{{ANDROID_NS}}}name") for c in flt.findall("category")}
    if assist_action in actions and default_category in cats:
        has_assist_filter = True
        break

if not has_assist_filter:
    flt = ET.SubElement(main_activity, "intent-filter")
    act = ET.SubElement(flt, "action")
    act.set(f"{{{ANDROID_NS}}}name", assist_action)
    cat = ET.SubElement(flt, "category")
    cat.set(f"{{{ANDROID_NS}}}name", default_category)

ET.indent(tree, space="    ")
tree.write(manifest_path, encoding="utf-8", xml_declaration=True)
PY

if command -v xmllint >/dev/null 2>&1; then
    xmllint --noout "$MANIFEST_PATH"
fi

echo "Updated $MANIFEST_PATH for Android permissions + One UI Digital Assistant (ACTION_ASSIST)."
echo "Next on Galaxy S24 / S23 Ultra: Settings -> Apps -> Choose default apps -> Digital assistant app -> P.I.X.I.E."
