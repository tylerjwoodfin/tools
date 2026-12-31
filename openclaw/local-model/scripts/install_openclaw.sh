#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OPENCLAW="$(cd "$(dirname "$0")/../.." && pwd)/openclaw-gateway"
if [[ ! -x "${OPENCLAW}" ]]; then
  OPENCLAW="$(command -v openclaw || true)"
fi
if [[ -z "${OPENCLAW}" ]]; then
  echo "openclaw CLI not found"
  exit 1
fi

echo "==> Ask LM Studio Gemma not to spend the reply on hidden reasoning"
python3 - <<'PY'
import json
from pathlib import Path
path = Path.home() / ".openclaw" / "openclaw.json"
if not path.is_file():
    raise SystemExit(f"missing {path}")
cfg = json.loads(path.read_text())
models = cfg.get("models", {}).get("providers", {}).get("lmstudio", {}).get("models", [])
updated = False
for model in models:
    if model.get("id") == "gemma4-26b":
        extra = model.setdefault("params", {}).setdefault("extra_body", {})
        extra["reasoning_effort"] = "none"
        updated = True
if not updated:
    raise SystemExit("lmstudio model gemma4-26b not found in openclaw.json")
path.write_text(json.dumps(cfg, indent=2) + "\n")
print("reasoning_effort=none")
PY

echo "==> Default Gemma to a 32,768 context when LM Studio loads it by itself"
python3 - <<'PY'
import json
from pathlib import Path
KEY = "llm.load.contextLength"
root = Path.home() / ".lmstudio/.internal/user-concrete-model-default-config"
paths = sorted(root.glob("*/gemma4-26b/*.json"))
if not paths:
    print("no saved LM Studio defaults for gemma4-26b; set the context to 32768 in its model settings")
for path in paths:
    cfg = json.loads(path.read_text())
    fields = cfg.setdefault("load", {}).setdefault("fields", [])
    field = next((item for item in fields if item.get("key") == KEY), None)
    if field is None:
        field = {"key": KEY}
        fields.append(field)
    if field.get("value") != 32768:
        field["value"] = 32768
        path.write_text(json.dumps(cfg, indent=2))
    print("contextLength=32768")
PY

echo "==> Linking local-model plugin"
"${OPENCLAW}" plugins install --link --force --accept-capabilities "${ROOT}/plugin" || \
  "${OPENCLAW}" plugins install -l --force --accept-capabilities "${ROOT}/plugin"
"${OPENCLAW}" plugins enable local-model --accept-capabilities || true
"${OPENCLAW}" config set plugins.entries.local-model.enabled true || true

LABEL="com.tyler.lmstudio-gemma"
AGENTS="${HOME}/Library/LaunchAgents"
PLIST="${AGENTS}/${LABEL}.plist"
NODE="$(command -v node || true)"
if [[ -z "${NODE}" ]]; then
  echo "node not found"
  exit 1
fi
mkdir -p "${AGENTS}"
cat > "${PLIST}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>${NODE}</string>
        <string>${ROOT}/scripts/ensure-model.js</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:${HOME}/.lmstudio/bin</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>StartInterval</key>
    <integer>900</integer>
    <key>StandardOutPath</key>
    <string>${HOME}/Library/Logs/lmstudio-gemma/stdout.log</string>
    <key>StandardErrorPath</key>
    <string>${HOME}/Library/Logs/lmstudio-gemma/stderr.log</string>
</dict>
</plist>
EOF
mkdir -p "${HOME}/Library/Logs/lmstudio-gemma"
UID_NUM="$(id -u)"
launchctl bootout "gui/${UID_NUM}" "${PLIST}" 2>/dev/null || true
launchctl bootstrap "gui/${UID_NUM}" "${PLIST}"
launchctl enable "gui/${UID_NUM}/${LABEL}" || true

# llama-server keeps up to 8 GB of old prompts by default. LM Studio has no option
# for that, but its llama-server inherits this variable from the login session.
CACHE_RAM_MIB=2048
ENV_LABEL="com.tyler.lmstudio-env"
ENV_PLIST="${AGENTS}/${ENV_LABEL}.plist"
echo "==> Cap the Gemma prompt cache at ${CACHE_RAM_MIB} MiB"
cat > "${ENV_PLIST}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${ENV_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/launchctl</string>
        <string>setenv</string>
        <string>LLAMA_ARG_CACHE_RAM</string>
        <string>${CACHE_RAM_MIB}</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
</dict>
</plist>
EOF
launchctl bootout "gui/${UID_NUM}" "${ENV_PLIST}" 2>/dev/null || true
launchctl bootstrap "gui/${UID_NUM}" "${ENV_PLIST}"
launchctl enable "gui/${UID_NUM}/${ENV_LABEL}" || true

echo "==> If the cache cap is new or changed, quit and reopen LM Studio to apply it."
echo "==> Done. Restart the gateway so the hook is live:"
echo "    ${OPENCLAW} gateway restart"
