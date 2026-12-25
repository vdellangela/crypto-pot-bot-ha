#!/bin/sh
# Home Assistant add-on entrypoint: read /data/options.json (Supervisor),
# export env for app.py, then exec the bot. Secrets (ha_token, webhook_url)
# come from the add-on options only — never from the repo or image.
set -e
exec python3 - <<'PYEOF'
import json, os, sys
opts = {}
try:
    with open("/data/options.json") as f:
        opts = json.load(f)
except Exception:
    opts = {}
os.environ.setdefault("POT_BOT_DB", "/data/pot.db")
os.environ.setdefault("POT_BOT_INGRESS", "1")
os.environ.setdefault("POT_BOT_PORT", "8000")
if opts.get("bind_address"):
    os.environ["POT_BOT_BIND"] = str(opts["bind_address"])
if opts.get("allowed_origin"):
    os.environ["POT_BOT_ALLOWED_ORIGINS"] = str(opts["allowed_origin"])
if opts.get("webhook_url"):
    os.environ["POT_BOT_WEBHOOK_URL"] = str(opts["webhook_url"])
# HA sensor push: explicit long-lived token if configured, else the
# Supervisor token every add-on receives at runtime.
token = str(opts.get("ha_token") or "") or os.environ.get("SUPERVISOR_TOKEN", "")
if token:
    os.environ["HA_TOKEN"] = token
    os.environ["HA_PUSH_SENSORS"] = "1"
os.execv(sys.executable, [sys.executable, "/app/app.py"])
PYEOF
