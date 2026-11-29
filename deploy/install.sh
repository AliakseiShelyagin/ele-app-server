#!/usr/bin/env bash
# Install the server on a Linux host (Debian/Ubuntu/Raspberry Pi OS) as systemd services.
#   sudo ./deploy/install.sh        # from a checkout of the server (any folder name: server/, ele-app-server/, ...)
#   sudo ELE_DEST=/srv/ele ./deploy/install.sh    # another install folder (default /opt/ele-app/server)
# Everything is relative to the server folder (the parent of deploy/): it is copied to $ELE_DEST,
# which gets a venv; the services ele-server + ele-exposure are enabled and started.
# Prerequisites: python3 (>= 3.10) with venv, rsync, tailscale logged in (for funnel/serve modes),
# and the secrets in .env next to config.json (copied to the install folder; else env.example is used).
set -euo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)"      # the server folder, whatever it is called
DEST="${ELE_DEST:-/opt/ele-app/server}"
DEST="${DEST%/}"
UNIT_DIR="${ELE_SYSTEMD_DIR:-/etc/systemd/system}"

id ele >/dev/null 2>&1 || useradd --system --home "$DEST" --shell /usr/sbin/nologin ele
mkdir -p "$DEST"
if [ "$SRC" != "$DEST" ]; then
  # data/, .venv, .env(.bak) and config.json of the installation are kept (.env is handled below)
  rsync -a --delete --exclude '/.venv' --exclude '/data' --exclude '/.env' --exclude '/.env.bak' --exclude '/.git' \
        --exclude '/config.json' --exclude '__pycache__' --exclude '/.pytest_cache' "$SRC/" "$DEST/"
  if [ -f "$DEST/config.json" ]; then
    # keep local values, add keys that are new in this version
    python3 "$SRC/deploy/merge_config.py" "$SRC/config.json" "$DEST/config.json"
  else
    cp "$SRC/config.json" "$DEST/config.json"
  fi
fi
python3 -m venv "$DEST/.venv"
"$DEST/.venv/bin/pip" install --upgrade pip -q
"$DEST/.venv/bin/pip" install -r "$DEST/requirements.txt" -q

# Secrets: the .env of the checkout (next to config.json) is the source; the server never writes it.
ENV_FILE="$DEST/.env"
LEGACY_ENV=/opt/ele-app/.env   # older installations kept the secrets in the workspace root
if [ "$SRC" != "$DEST" ] && [ -f "$SRC/.env" ]; then
  if [ -f "$ENV_FILE" ] && ! cmp -s "$SRC/.env" "$ENV_FILE"; then
    cp -p "$ENV_FILE" "$ENV_FILE.bak"; echo ">> $ENV_FILE replaced by $SRC/.env (previous one: $ENV_FILE.bak)"
  elif [ ! -f "$ENV_FILE" ]; then
    echo ">> copied $SRC/.env to $ENV_FILE"
  fi
  cp "$SRC/.env" "$ENV_FILE"
elif [ ! -f "$ENV_FILE" ] && [ "$DEST" = /opt/ele-app/server ] && [ -f "$LEGACY_ENV" ]; then
  mv "$LEGACY_ENV" "$ENV_FILE"; echo ">> moved $LEGACY_ENV to $ENV_FILE"
fi
[ -f "$ENV_FILE" ] || { cp "$DEST/env.example" "$ENV_FILE"; echo ">> fill in $ENV_FILE (or put a .env next to $SRC/config.json and run again)"; }
chmod 600 "$ENV_FILE"; [ ! -f "$ENV_FILE.bak" ] || chmod 600 "$ENV_FILE.bak"
# older configs pointed at the root .env
sed -i 's#"env_file": "../.env"#"env_file": ".env"#' "$DEST/config.json"
chmod +x "$DEST/deploy/"*.sh
chown -R ele:ele "$DEST"

# The service user must be able to pass through every parent folder: with a strict root umask
# (027/077) mkdir -p creates e.g. /opt/ele-app without "x" for others and the service cannot start.
# Only the traverse bit is added (o+x: enter, not list), and only where it is missing.
as_ele() { if command -v runuser >/dev/null 2>&1; then runuser -u ele -- "$@"; else sudo -u ele "$@"; fi; }
d="$(dirname "$DEST")"
while [ "$d" != "/" ]; do
  if ! as_ele test -x "$d"; then
    chmod o+x "$d"; echo ">> $d: added o+x so the ele user can reach $DEST"
  fi
  d="$(dirname "$d")"
done
as_ele test -r "$DEST/src/main.py" -a -x "$DEST/.venv/bin/python" \
  || { echo "error: the ele user cannot read $DEST (check the permissions of $DEST and its parents)" >&2; exit 1; }

# the unit files are templates: @SERVER_DIR@ becomes the install folder
for unit in ele-server ele-exposure; do
  sed "s#@SERVER_DIR@#$DEST#g" "$DEST/deploy/$unit.service" > "$UNIT_DIR/$unit.service"
  chmod 644 "$UNIT_DIR/$unit.service"
done
systemctl daemon-reload
systemctl enable --now ele-server.service ele-exposure.service
systemctl --no-pager status ele-server.service | head -5
echo "done. switch exposure with: sudo $DEST/deploy/exposure.sh funnel|serve|direct"
