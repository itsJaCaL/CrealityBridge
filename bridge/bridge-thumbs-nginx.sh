#!/bin/bash
# ==============================================================================
# File pictures for the Creality app and new web workbench
#
# Like Creality's own printers, the app fetches each file's picture from the printer itself:
#   http://<printer>/downloads/thumbnail/<picture name>
# Port 80 belongs to Mainsail/Fluidd's nginx, so this adds one small rule to that nginx site that passes
# /downloads/ (and /humbnail/) on to the bridge's picture server on 127.0.0.1. Nothing else in Mainsail/Fluidd
# changes. The site file is backed up first, and if nginx doesn't accept the change, the backup is put back.
#
#   sudo bash bridge-thumbs-nginx.sh            add or update the rule
#   sudo bash bridge-thumbs-nginx.sh --remove   take it out again
# ==============================================================================
set -u

C_GREEN="\033[1;32m"; C_YELLOW="\033[1;33m"; C_RED="\033[1;31m"; C_RESET="\033[0m"
ok()   { echo -e "${C_GREEN}[+] $*${C_RESET}"; }
warn() { echo -e "${C_YELLOW}[!] $*${C_RESET}"; }
fail() { echo -e "${C_RED}[!] $*${C_RESET}"; exit 1; }

[[ $EUID -eq 0 || -n "${THUMBS_TEST:-}" ]] || fail "Run this with sudo: sudo bash $0"

NGINX_ETC="${NGINX_ETC:-/etc/nginx}"  # changed only by tests
SNIPPET=$NGINX_ETC/snippets/creality-bridge-thumbs.conf
INCLUDE_LINE="include $SNIPPET;  # Creality app file pictures (CrealityBridge)"
BACKUP_DIR=$NGINX_ETC/creality-bridge-backup
STAMP="$(date +%Y%m%d-%H%M%S)"

NGINX_BIN="${NGINX_BIN:-$(command -v nginx || true)}"
[[ -n "$NGINX_BIN" ]] || { [[ -x /usr/sbin/nginx ]] && NGINX_BIN=/usr/sbin/nginx; }
[[ -n "$NGINX_BIN" ]] || fail "nginx is not installed here, so there is nothing to set up. (Mainsail/Fluidd normally bring it.)"

# The bridge's picture port: "thumbnail_port" in its config.json (default 7128).
USER_HOME="$(getent passwd "${SUDO_USER:-root}" | cut -d: -f6)"
CONFIG="${BRIDGE_CONFIG:-$USER_HOME/CrealityBridge/bridge/config.json}"
PORT="$(python3 -c 'import json, sys
try: print(int(json.load(open(sys.argv[1])).get("thumbnail_port", 7128) or 0))
except Exception: print(7128)' "$CONFIG" 2>/dev/null || echo 7128)"

# The nginx site that answers on port 80 (Mainsail or Fluidd).
SITE=""
for f in "$NGINX_ETC"/sites-enabled/* "$NGINX_ETC"/conf.d/*.conf; do
    [[ -f "$f" ]] || continue
    if grep -qE '^[[:space:]]*listen[[:space:]]+([0-9.]+:)?80([^0-9]|$)' "$f"; then
        SITE="$(readlink -f "$f")"
        break
    fi
done
[[ -n "$SITE" ]] || fail "Couldn't find the nginx site on port 80 (Mainsail/Fluidd). Nothing was changed."

reload_or_restore() {  # reload_or_restore BACKUP_FILE SNIPPET_WAS_NEW
    if "$NGINX_BIN" -t >/tmp/creality-bridge-nginx-test.log 2>&1; then
        systemctl reload nginx && return 0
        warn "nginx accepted the change but did not reload. Try: sudo systemctl reload nginx"
        return 0
    fi
    cp -p "$1" "$SITE"
    [[ "$2" == "1" ]] && rm -f "$SNIPPET"
    echo "nginx said:"; sed 's/^/    /' /tmp/creality-bridge-nginx-test.log
    fail "nginx didn't accept the change, so everything was put back as it was. Mainsail/Fluidd are unaffected."
}

mkdir -p "$BACKUP_DIR"
BACKUP="$BACKUP_DIR/$(basename "$SITE").$STAMP"
cp -p "$SITE" "$BACKUP"
[[ -f "$SNIPPET" ]] && cp -p "$SNIPPET" "$BACKUP_DIR/$(basename "$SNIPPET").$STAMP"

if [[ "${1:-}" == "--remove" ]]; then
    sed -i "\#include $SNIPPET;#d" "$SITE"
    rm -f "$SNIPPET"
    reload_or_restore "$BACKUP" 0
    ok "The picture rule is gone. Mainsail/Fluidd are as before. (Backup: $BACKUP)"
    exit 0
fi

[[ "$PORT" -gt 0 ]] || fail "\"thumbnail_port\" is 0 in $CONFIG, so the bridge's picture server is off. Nothing was changed."

SNIPPET_NEW=0
[[ -f "$SNIPPET" ]] || SNIPPET_NEW=1
mkdir -p "$(dirname "$SNIPPET")"
cat > "$SNIPPET" <<EOF
# Creality app file pictures, answered by CrealityBridge's picture server (bridge-thumbs-nginx.sh).
# ^~ keeps nginx's other rules from taking these addresses.
location ^~ /downloads/ {
    proxy_pass http://127.0.0.1:$PORT;
    proxy_http_version 1.1;
    proxy_set_header Host \$host;
    access_log off;
}
location ^~ /humbnail/ {
    proxy_pass http://127.0.0.1:$PORT;
    proxy_http_version 1.1;
    proxy_set_header Host \$host;
    access_log off;
}
EOF

if grep -qF "include $SNIPPET;" "$SITE"; then
    echo "[*] The rule was already in $(basename "$SITE"); updated it (bridge port $PORT)."
else
    # Put the include right after the site's "listen 80" line, inside the same server block.
    LINE="$(grep -nE '^[[:space:]]*listen[[:space:]]+([0-9.]+:)?80([^0-9]|$)' "$SITE" | head -1 | cut -d: -f1)"
    sed -i "${LINE}a\\    $INCLUDE_LINE" "$SITE"
fi

reload_or_restore "$BACKUP" "$SNIPPET_NEW"
ok "nginx now passes the app's picture requests to the bridge (port $PORT). Backup of the old site file: $BACKUP"

# Check: the bridge should answer (404 for a made-up file) and Mainsail/Fluidd should still load.
sleep 1
PIC="$(curl -s -o /dev/null -m 5 -w '%{http_code} %{content_type}' http://127.0.0.1/downloads/thumbnail/none.png || true)"
WEB="$(curl -s -o /dev/null -m 5 -w '%{http_code}' http://127.0.0.1/ || true)"
if [[ "$PIC" == 404\ text/plain* ]]; then
    ok "The bridge's picture server is answering through nginx."
elif [[ "$PIC" == 502* ]]; then
    warn "nginx is set up, but the bridge's picture server isn't answering yet. Restart the bridge"
    warn "(sudo systemctl restart creality_bridge) and it will start working."
else
    warn "Unexpected answer from the picture address ($PIC). The bridge may need updating."
fi
if [[ "$WEB" == "200" ]]; then
    ok "Mainsail/Fluidd still loads normally."
else
    warn "Mainsail/Fluidd answered HTTP $WEB. To undo this change: sudo bash $0 --remove"
fi
