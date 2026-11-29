#!/usr/bin/env bash
# Switch how the server is reachable. The mode is stored in config.json (exposure.mode).
#
#   exposure.sh funnel   public HTTPS through Tailscale Funnel (https://<host>.<tailnet>.ts.net)
#   exposure.sh serve    HTTPS for tailnet devices only (Tailscale Serve)
#   exposure.sh direct   no tailscale; server listens on 0.0.0.0:<port> for a normal DNS name /
#                        reverse proxy (put TLS in front, e.g. caddy or nginx)
#   exposure.sh apply    (re)apply the mode from config.json - used by ele-exposure.service
#   exposure.sh off      remove the tailscale funnel/serve mapping
#   exposure.sh status
set -euo pipefail
DIR="$(cd "$(dirname "$0")/.." && pwd)"
CONFIG="${ELE_CONFIG:-$DIR/config.json}"
PY="$DIR/.venv/bin/python"
[ -x "$PY" ] || PY=python3

cfg() { "$PY" -c "import json,sys;c=json.load(open('$CONFIG'));print(eval('c'+sys.argv[1]))" "$1"; }
set_mode() {
  "$PY" - "$CONFIG" "$1" <<'EOF'
import json, sys
path, mode = sys.argv[1], sys.argv[2]
c = json.load(open(path, encoding="utf-8"))
c["exposure"]["mode"] = mode
c["server"]["host"] = "0.0.0.0" if mode == "direct" else "127.0.0.1"
open(path, "w", encoding="utf-8").write(json.dumps(c, indent=2, ensure_ascii=False) + "\n")
EOF
}

PORT="$(cfg "['server']['port']")"

off() {
  tailscale funnel reset >/dev/null 2>&1 || true
  tailscale serve reset >/dev/null 2>&1 || true
}

apply() {
  local mode
  mode="$(cfg "['exposure']['mode']")"
  off
  case "$mode" in
    funnel) tailscale funnel --bg --https=443 "http://127.0.0.1:$PORT" ;;
    serve)  tailscale serve --bg --https=443 "http://127.0.0.1:$PORT" ;;
    direct) echo "direct mode: server listens on 0.0.0.0:$PORT" ;;
    *) echo "unknown exposure.mode '$mode'" >&2; exit 1 ;;
  esac
}

case "${1:-status}" in
  funnel|serve|direct)
    set_mode "$1"
    if systemctl is-active --quiet ele-server 2>/dev/null; then
      sudo systemctl restart ele-server   # host may have changed; ele-exposure follows (PartOf)
      sudo systemctl restart ele-exposure
    else
      apply
    fi
    echo "exposure mode: $1" ;;
  apply) apply ;;
  off) off ;;
  status)
    echo "config mode: $(cfg "['exposure']['mode']"), host $(cfg "['server']['host']"):$PORT"
    tailscale funnel status 2>/dev/null || true ;;
  *) sed -n '2,12p' "$0"; exit 1 ;;
esac
