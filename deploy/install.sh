#!/usr/bin/env bash
# Install the server on a Linux host (Debian/Ubuntu/Raspberry Pi OS) as systemd services.
#   sudo ./server/deploy/install.sh            # from a checkout of the repository
# Result: /opt/ele-app with a venv, services ele-server + ele-exposure enabled and started.
# Prerequisites: python3 (>= 3.10) with venv, tailscale logged in (for funnel/serve modes),
# and /opt/ele-app/server/.env with the secrets (see server/env.example).
set -euo pipefail
SRC="$(cd "$(dirname "$0")/../.." && pwd)"
DEST=/opt/ele-app

id ele >/dev/null 2>&1 || useradd --system --home "$DEST" --shell /usr/sbin/nologin ele
mkdir -p "$DEST"
if [ "$SRC" != "$DEST" ]; then
  rsync -a --delete --exclude '/server/.venv' --exclude '/server/data' --exclude '/.env' --exclude '/server/.env' --exclude '/app/build' --exclude '/.git' \
        --exclude '/server/config.json' "$SRC/" "$DEST/"
  if [ -f "$DEST/server/config.json" ]; then
    # keep local values, add keys that are new in this version
    python3 "$SRC/server/deploy/merge_config.py" "$SRC/server/config.json" "$DEST/server/config.json"
  else
    cp "$SRC/server/config.json" "$DEST/server/config.json"
  fi
fi
python3 -m venv "$DEST/server/.venv"
"$DEST/server/.venv/bin/pip" install --upgrade pip -q
"$DEST/server/.venv/bin/pip" install -r "$DEST/server/requirements.txt" -q
ENV_FILE="$DEST/server/.env"
if [ ! -f "$ENV_FILE" ] && [ -f "$DEST/.env" ]; then
  # older installations kept the secrets in the repository root
  mv "$DEST/.env" "$ENV_FILE"; echo ">> moved $DEST/.env to $ENV_FILE"
fi
[ -f "$ENV_FILE" ] || { cp "$DEST/server/env.example" "$ENV_FILE"; echo ">> fill in $ENV_FILE"; }
chmod 600 "$ENV_FILE"
# older configs pointed at the root .env
sed -i 's#"env_file": "../.env"#"env_file": ".env"#' "$DEST/server/config.json"
chmod +x "$DEST/server/deploy/"*.sh
chown -R ele:ele "$DEST"

install -m 644 "$DEST/server/deploy/ele-server.service" /etc/systemd/system/ele-server.service
install -m 644 "$DEST/server/deploy/ele-exposure.service" /etc/systemd/system/ele-exposure.service
systemctl daemon-reload
systemctl enable --now ele-server.service ele-exposure.service
systemctl --no-pager status ele-server.service | head -5
echo "done. switch exposure with: sudo $DEST/server/deploy/exposure.sh funnel|serve|direct"
