#!/bin/bash
set -e

# ==============================================================================
# Creality Cloud Universal Klipper Bridge & WebRTC Video Relay Installer
# ==============================================================================

REPO_RAW_URL="https://raw.githubusercontent.com/itsJaCaL/CrealityBridge/main"

# Enforce sudo but extract the REAL user
if [[ $EUID -ne 0 ]]; then
    echo -e "\033[1;31m[!] This script must be run with sudo: sudo bash $0\033[0m"
    exit 1
fi

if [[ -n "$SUDO_USER" && "$SUDO_USER" != "root" ]]; then
    CURRENT_USER="$SUDO_USER"
else
    echo -e "\033[1;31m[!] Do not run this directly as root. Run as your normal user with sudo.\033[0m"
    exit 1
fi

USER_HOME=$(getent passwd "$CURRENT_USER" | cut -d: -f6)
INSTALL_DIR="$USER_HOME/CrealityBridge"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Color Definitions for a Sexy UI
C_CYAN="\033[1;36m"
C_GREEN="\033[1;32m"
C_YELLOW="\033[1;33m"
C_RED="\033[1;31m"
C_RESET="\033[0m"

print_banner() {
    clear
    echo -e "${C_CYAN}============================================================${C_RESET}"
    echo -e "${C_CYAN}   🚀 Creality Cloud Universal Klipper Bridge & Video Relay ${C_RESET}"
    echo -e "${C_CYAN}============================================================${C_RESET}"
}

fetch_file() {
    local rel_path="$1"
    local dest_path="$2"
    local src_path="$SCRIPT_DIR/$rel_path"
    if [[ -f "$src_path" ]]; then
        if [[ "$(realpath "$src_path" 2>/dev/null)" != "$(realpath "$dest_path" 2>/dev/null)" ]]; then
            cp "$src_path" "$dest_path"
        fi
    else
        # -f: fail on HTTP errors instead of saving a "404: Not Found" page as the script
        curl -fsSL "$REPO_RAW_URL/$rel_path" -o "$dest_path"
    fi
}

# write_json FILE KEY...
# Merges keys into a JSON file (keeping any keys already there) and writes it with mode 600.
# Each value comes from an env var, so quotes and backslashes can't break the JSON:
#   JV_<key>  = string value     JR_<key> = raw JSON value (true/false/numbers)
# Prefix a KEY with "?" to only set it when the file doesn't already have a non-empty value.
write_json() {
    local file="$1"; shift
    JSON_FILE="$file" JSON_KEYS="$*" python3 - <<'PY'
import json, os
path = os.environ["JSON_FILE"]
cfg = {}
if os.path.exists(path):
    try:
        with open(path) as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
for key in os.environ["JSON_KEYS"].split():
    only_if_missing = key.startswith("?")
    key = key.lstrip("?")
    if only_if_missing and cfg.get(key):
        continue
    if "JR_" + key in os.environ:
        cfg[key] = json.loads(os.environ["JR_" + key])
    elif "JV_" + key in os.environ:
        cfg[key] = os.environ["JV_" + key]
tmp = path + ".tmp"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(cfg, f, indent=4)
os.replace(tmp, path)
PY
}

json_get() {  # json_get FILE KEY -> prints the value, or nothing
    python3 -c 'import json,sys
try: print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")
except Exception: pass' "$1" "$2" 2>/dev/null
}

BRIDGE_CONFIG="$INSTALL_DIR/bridge/config.json"
VIDEO_CONFIG="$INSTALL_DIR/video-relay/video_config.json"
VENV_DIR="$INSTALL_DIR/video-relay/venv_video"
VIDEO_PKG_STAMP="$VENV_DIR/.crealitybridge_packages"

as_user() { sudo -H -u "$CURRENT_USER" "$@"; }

# Lets the Creality app fetch file pictures from the printer: one nginx rule passing /downloads/ to the bridge.
# Never stops the install: Mainsail/Fluidd keep working whatever happens here.
setup_picture_rule() {
    fetch_file "bridge/bridge-thumbs-nginx.sh" "$INSTALL_DIR/bridge/bridge-thumbs-nginx.sh" || return 0
    echo -e "${C_CYAN}--- File pictures for the Creality app (nginx) ---${C_RESET}"
    if ! SUDO_USER="$CURRENT_USER" bash "$INSTALL_DIR/bridge/bridge-thumbs-nginx.sh" "$@"; then
        echo -e "${C_YELLOW}[!] File pictures in the app are not set up (see above). Everything else works.${C_RESET}"
    fi
}

url_host() {  # url_host URL -> just the host
    python3 -c 'import sys, urllib.parse
u = sys.argv[1]
print(urllib.parse.urlsplit(u if "://" in u else "http://" + u).hostname or "")' "$1" 2>/dev/null || true
}

is_loopback_url() {
    case "$(url_host "$1")" in ""|localhost|127.*|::1) return 0 ;; *) return 1 ;; esac
}

# Building packages or restarting services is heavy on a small board, so don't do it mid-print unasked.
confirm_not_printing() {
    local url state answer
    url="$(json_get "$BRIDGE_CONFIG" moonraker_url)"
    [[ -n "$url" ]] || return 0
    case "$url" in *://*) ;; *) url="http://$url" ;; esac
    state="$(curl -s -m 5 "${url%/}/printer/objects/query?print_stats" | python3 -c 'import json, sys
try: print(json.load(sys.stdin)["result"]["status"]["print_stats"]["state"])
except Exception: pass' 2>/dev/null || true)"
    if [[ "$state" == "printing" || "$state" == "paused" ]]; then
        echo -e "${C_YELLOW}[!] The printer is $state. This can slow the board down enough to spoil the print.${C_RESET}"
        read -p "Carry on anyway? (y/N): " answer || true
        [[ "$answer" =~ ^[Yy]$ ]] || { echo "Stopped. Nothing was changed."; exit 1; }
    fi
}

# Works out which Python packages the video relay needs on this board -> VIDEO_PIP_PKGS (array).
choose_video_packages() {
    VIDEO_ARCH="$(uname -m)"
    case "$VIDEO_ARCH" in
        arm*|aarch64) VIDEO_USE_SYSTEM_CV=1 ;;
        *) VIDEO_USE_SYSTEM_CV=0 ;;
    esac
    local common=(aiohttp websockets websocket-client requests paho-mqtt)
    if [ "$VIDEO_USE_SYSTEM_CV" = "1" ]; then
        # Pick the aiortc release that accepts the distro's PyAV, or pip tries to compile another PyAV:
        # bookworm has PyAV 10 (aiortc 1.9 needs <13), trixie has PyAV 14 (aiortc 1.13 needs 14.x).
        # Build aiortc here so it links this board's libvpx (piwheels' prebuilt one wants a newer
        # libvpx than bookworm has).
        SYSTEM_AV_MAJOR="$(/usr/bin/python3 -c 'import av; print(av.__version__.split(".")[0])' 2>/dev/null || echo 0)"
        if [ "$SYSTEM_AV_MAJOR" -ge 14 ]; then
            AIORTC_VERSION="1.13.0"
        else
            AIORTC_VERSION="1.9.0"
        fi
        VIDEO_PIP_PKGS=(--no-binary aiortc "aiortc==$AIORTC_VERSION" "${common[@]}")
    else
        # NumPy 1.x has no packages for Python 3.13 and newer.
        VIDEO_PIP_PKGS=(--prefer-binary aiortc "${common[@]}" "numpy<2; python_version < '3.13'" opencv-python-headless)
    fi
}

video_packages_work() {
    [[ -x "$VENV_DIR/bin/python3" ]] && as_user "$VENV_DIR/bin/python3" -c "import aiortc, aiohttp, websocket, cv2, numpy, av; av.CodecContext.create('libx264', 'w')" 2>/dev/null
}

install_video_packages() {
    echo -e "${C_YELLOW}[*] Installing system packages (FFmpeg & Dev Tools)...${C_RESET}"
    apt-get update -qq
    apt-get install -y -qq python3-venv python3-pip python3-dev ffmpeg \
        libavdevice-dev libavfilter-dev libopus-dev libvpx-dev pkg-config \
        libsrtp2-dev libssl-dev libffi-dev curl

    case "$(uname -m)" in arm*|aarch64) VIDEO_USE_SYSTEM_CV=1 ;; *) VIDEO_USE_SYSTEM_CV=0 ;; esac

    # On ARM (Raspberry Pi etc.) pip often has no ready-made OpenCV wheel and falls back to
    # building it from source, which fails (or takes hours on a Pi 3). Use the distro's
    # OpenCV and NumPy instead and let the venv see them.
    if [ "$VIDEO_USE_SYSTEM_CV" = "1" ]; then
        echo -e "${C_YELLOW}[*] ARM board ($(uname -m)): installing OpenCV from the system packages...${C_RESET}"
        # python3-av links the system FFmpeg, which has libx264 (the H.264 encoder the viewer needs).
        apt-get install -y -qq python3-opencv python3-numpy python3-av
    fi

    echo -e "${C_YELLOW}[*] Building Python virtual environment (venv_video)...${C_RESET}"
    if [ "$VIDEO_USE_SYSTEM_CV" = "1" ]; then
        # --clear so a venv left by an earlier failed run is rebuilt.
        as_user python3 -m venv --clear --system-site-packages "$VENV_DIR"
    else
        as_user python3 -m venv --clear "$VENV_DIR"
    fi

    choose_video_packages  # after apt, because it looks at the system's PyAV
    echo -e "${C_YELLOW}[*] Installing WebRTC & OpenCV Python packages (this may take a while on a Pi)...${C_RESET}"
    VENV_PIP="$INSTALL_DIR/video-relay/venv_video/bin/pip"
    VIDEO_PIP_LOG="$INSTALL_DIR/video-relay/pip-install.log"
    {
        sudo -u $CURRENT_USER "$VENV_PIP" install --upgrade pip &&
        sudo -u $CURRENT_USER "$VENV_PIP" install "${VIDEO_PIP_PKGS[@]}"
    } >"$VIDEO_PIP_LOG" 2>&1 || true
    if ! video_packages_work; then
        echo -e "${C_RED}[!] The video relay's Python packages did not install. Last lines of the pip output:${C_RESET}"
        tail -n 25 "$VIDEO_PIP_LOG"
        echo -e "${C_RED}    Full log: $VIDEO_PIP_LOG${C_RESET}"
        exit 1
    fi
    echo "${VIDEO_PIP_PKGS[*]}" | as_user tee "$VIDEO_PKG_STAMP" >/dev/null
}

install_video_files() {
    echo -e "${C_YELLOW}[*] Downloading official signaling scripts...${C_RESET}"
    # Pinned to a known commit so a change upstream can't silently break (or alter) installs.
    SIGNALING_COMMIT="42622164d97a006cfe10a54327bb3db4c17d5837"
    curl -fsSL "https://raw.githubusercontent.com/crealitycloud/OctoPrint-CrealityCloud-With-Video/${SIGNALING_COMMIT}/octoprint_crealitycloud/signaling_channel.py" \
        -o "$INSTALL_DIR/video-relay/signaling_channel.py.tmp"
    mv "$INSTALL_DIR/video-relay/signaling_channel.py.tmp" "$INSTALL_DIR/video-relay/signaling_channel.py"

    fetch_file "video-relay/webrtc_manager.py" "$INSTALL_DIR/video-relay/webrtc_manager.py"
    fetch_file "video-relay/webrtc_relay.py" "$INSTALL_DIR/video-relay/webrtc_relay.py"
}

install_bridge_packages() {
    echo -e "${C_YELLOW}[*] Checking Python dependencies for Bridge...${C_RESET}"
    if ! sudo -u $CURRENT_USER python3 -c "import paho.mqtt.client, requests" 2>/dev/null; then
        echo -e "${C_YELLOW}[*] Installing paho-mqtt and requests...${C_RESET}"
        PIP_LOG="$INSTALL_DIR/bridge/pip-install.log"
        { sudo -u $CURRENT_USER pip3 install paho-mqtt requests --break-system-packages \
            || sudo -u $CURRENT_USER pip3 install paho-mqtt requests; } >"$PIP_LOG" 2>&1 || true
        if ! sudo -u $CURRENT_USER python3 -c "import paho.mqtt.client, requests" 2>/dev/null; then
            echo -e "${C_RED}[!] Could not install paho-mqtt / requests. Last lines of the pip output:${C_RESET}"
            tail -n 25 "$PIP_LOG"
            echo -e "${C_RED}    Full log: $PIP_LOG${C_RESET}"
            exit 1
        fi
    fi
}

if [[ "$1" == "--check" ]]; then
    [[ -f "$SCRIPT_DIR/bridge/creality_check.py" ]] || { echo -e "${C_RED}[!] bridge/creality_check.py is missing. Update first.${C_RESET}"; exit 1; }
    CHECK_DIR="$INSTALL_DIR"
    [[ -f "$CHECK_DIR/bridge/creality_check.py" ]] || CHECK_DIR="$SCRIPT_DIR"
    as_user python3 "$CHECK_DIR/bridge/creality_check.py" && exit 0 || exit $?
fi

if [[ "$1" == "--update" ]]; then
    if ! as_user git -C "$SCRIPT_DIR" rev-parse --git-dir >/dev/null 2>&1; then
        echo -e "${C_RED}[!] $SCRIPT_DIR was not made with 'git clone', so it can't update itself.${C_RESET}"
        exit 1
    fi
    if [[ -n "$(as_user git -C "$SCRIPT_DIR" status --porcelain --untracked-files=no)" ]]; then
        echo -e "${C_RED}[!] These program files were edited here, so the update stopped to avoid losing the edits:${C_RESET}"
        as_user git -C "$SCRIPT_DIR" status --short --untracked-files=no
        echo "    To drop an edit: git -C $SCRIPT_DIR checkout -- FILE   (your config.json settings are not affected)"
        exit 1
    fi
    confirm_not_printing
    echo -e "${C_YELLOW}[*] Getting the latest version...${C_RESET}"
    if ! as_user git -C "$SCRIPT_DIR" pull --ff-only; then
        echo -e "${C_RED}[!] Could not update (see the message above). Nothing was changed.${C_RESET}"
        exit 1
    fi
    # Hand over to the new installer: this one is the old version.
    exec bash "$SCRIPT_DIR/install.sh" --finish-update
fi

if [[ "$1" == "--finish-update" ]]; then  # used by --update
    if [[ -f /etc/systemd/system/creality_bridge.service ]]; then
        install_bridge_packages
        fetch_file "bridge/creality_master_bridge.py" "$INSTALL_DIR/bridge/creality_master_bridge.py"
        fetch_file "bridge/creality_login.py" "$INSTALL_DIR/bridge/creality_login.py"
        fetch_file "bridge/creality_check.py" "$INSTALL_DIR/bridge/creality_check.py"
        chown -R $CURRENT_USER:$CURRENT_USER "$INSTALL_DIR/bridge"
        systemctl restart creality_bridge.service
        echo -e "${C_GREEN}[+] Bridge updated and restarted.${C_RESET}"
        setup_picture_rule
    fi
    if [[ -f /etc/systemd/system/creality_video.service ]]; then
        # Rebuilding takes minutes on a Pi, so only do it when the packages are broken or the list changed.
        choose_video_packages
        if ! video_packages_work || { [[ -f "$VIDEO_PKG_STAMP" ]] && [[ "$(cat "$VIDEO_PKG_STAMP")" != "${VIDEO_PIP_PKGS[*]}" ]]; }; then
            install_video_packages
        fi
        install_video_files
        chown -R $CURRENT_USER:$CURRENT_USER "$INSTALL_DIR/video-relay"
        systemctl restart creality_video.service
        echo -e "${C_GREEN}[+] Video relay updated and restarted.${C_RESET}"
    fi
    echo -e "${C_GREEN}[+] Up to date.${C_RESET} Check everything with: sudo bash $0 --check"
    exit 0
fi

print_banner

if [[ "$1" == "--uninstall" ]]; then
    echo -e "${C_YELLOW}[*] Uninstalling services and removing files...${C_RESET}"
    if [[ -f "$INSTALL_DIR/bridge/bridge-thumbs-nginx.sh" ]]; then
        SUDO_USER="$CURRENT_USER" bash "$INSTALL_DIR/bridge/bridge-thumbs-nginx.sh" --remove || true
    fi
    systemctl stop creality_bridge.service 2>/dev/null || true
    systemctl disable creality_bridge.service 2>/dev/null || true
    rm -f /etc/systemd/system/creality_bridge.service
    systemctl stop creality_video.service 2>/dev/null || true
    systemctl disable creality_video.service 2>/dev/null || true
    rm -f /etc/systemd/system/creality_video.service
    systemctl daemon-reload
    rm -rf "$INSTALL_DIR"
    rm -rf "/root/CrealityBridge" 2>/dev/null || true

    if [[ -f /swapfile ]] && grep -qx '/swapfile none swap sw 0 0' /etc/fstab; then
        echo -e "\n${C_YELLOW}[?] A 2 GB /swapfile is set up. The video installer creates one on low-RAM boards,"
        echo -e "    but it may also be your own.${C_RESET}"
        read -p "Remove /swapfile and its /etc/fstab line? (y/N): " RM_SWAP
        if [[ "$RM_SWAP" =~ ^[Yy]$ ]]; then
            swapoff /swapfile 2>/dev/null || true
            sed -i '\|^/swapfile none swap sw 0 0$|d' /etc/fstab
            rm -f /swapfile
            echo -e "${C_GREEN}[+] Swapfile removed.${C_RESET}"
        fi
    fi
    echo -e "${C_CYAN}[i] The pip packages paho-mqtt and requests were left installed for $CURRENT_USER (other tools may use them)."
    echo -e "    To remove them: pip3 uninstall paho-mqtt requests${C_RESET}"
    echo -e "${C_GREEN}[+] Uninstalled cleanly!${C_RESET}"
    exit 0
fi

REPAIR_VIDEO=0
if [[ "$1" == "--repair-video" ]]; then
    INSTALL_MODE=5
else
echo -e "\n${C_CYAN}Select Installation Mode:${C_RESET}"
echo "  [1] Telemetry & Control Bridge Only (Sonic Pad / Nebula Pad / No Cam)"
echo "  [2] All-in-One: Bridge + Local WebRTC Video Relay (Pi 5 / Pi 3B+ / CB1)"
echo "  [3] Remote Video Relay Node Only (TrueNAS VM / Proxmox / Home Server)"
echo "  [4] Uninstall Everything"
echo "  [5] Repair Video Only (keeps your settings and sign-in)"
echo "  [6] Update to the Latest Version"
echo "  [7] Check for Problems (changes nothing)"
read -p "Enter choice [1-7]: " INSTALL_MODE

fi

case "$INSTALL_MODE" in
    1|2|3|5) ;;
    4) exec bash "$0" --uninstall ;;
    6) exec bash "$0" --update ;;
    7) exec bash "$0" --check ;;
    *) echo -e "${C_RED}[!] Please choose a number from 1 to 7.${C_RESET}"; exit 1 ;;
esac

if [[ "$INSTALL_MODE" == "5" ]]; then
    REPAIR_VIDEO=1
    # Which kind of video install is this? A remote node has its own video_config.json open to the
    # network; otherwise the bridge on this box must be set to use a relay on this box.
    if [[ -n "$(json_get "$VIDEO_CONFIG" bind_host)" && "$(json_get "$VIDEO_CONFIG" bind_host)" != "127.0.0.1" ]]; then
        INSTALL_MODE=3
    elif [[ -f "$BRIDGE_CONFIG" ]] && is_loopback_url "$(json_get "$BRIDGE_CONFIG" video_relay_url)" \
            && [[ -n "$(json_get "$BRIDGE_CONFIG" video_enabled)" || -f "$VIDEO_CONFIG" || -d "$VENV_DIR" ]]; then
        INSTALL_MODE=2
    else
        echo -e "${C_RED}[!] There is no video setup on this device to repair.${C_RESET}"
        echo "    Run the installer again and choose [2] (bridge + video) or [3] (video only, for another machine)."
        echo "    If your video runs on another machine, run the repair there."
        exit 1
    fi
    confirm_not_printing
fi

mkdir -p "$INSTALL_DIR/bridge" "$INSTALL_DIR/video-relay"
fetch_file "bridge/creality_check.py" "$INSTALL_DIR/bridge/creality_check.py"

# Shared secret between the bridge and the video relay's /control endpoint (mode 2 writes both ends).
RELAY_SECRET="$(tr -dc A-Za-z0-9 </dev/urandom | head -c 32)"

# ==============================================================================
# STEP A: Configure Telemetry & Control Bridge
# ==============================================================================
if [[ "$REPAIR_VIDEO" == "0" && ( "$INSTALL_MODE" == "1" || "$INSTALL_MODE" == "2" ) ]]; then
    echo -e "\n${C_CYAN}============================================================${C_RESET}"
    echo -e "${C_CYAN}                CREALITY CLOUD AUTHENTICATION                ${C_RESET}"
    echo -e "${C_CYAN}============================================================${C_RESET}"
    echo "To connect your printer to Creality Cloud:"
    echo "  1. In the Creality Cloud app: Workbench -> + -> Raspberry Pi (adds the device)."
    echo "  2. Sign in below with the same Creality Cloud email and password."
    echo "     (Your password is used once to fetch the key and is never saved.)"
    echo -e "${C_CYAN}============================================================${C_RESET}\n"
    EXISTING_TB="$(json_get "$BRIDGE_CONFIG" tb_token)"
    HAS_SIGNIN="false"
    [[ -n "$EXISTING_TB" && "$EXISTING_TB" != CC_* ]] && HAS_SIGNIN="true"

    echo "  [1] Sign in to Creality Cloud (recommended: browser with Google/Apple/Facebook/X/email, or email + password)"
    echo "  [2] Paste a downloaded .tk key file instead"
    if [[ "$HAS_SIGNIN" == "true" ]]; then
        echo "  [3] Keep this printer's existing sign-in (reinstall/update)"
    fi
    DEFAULT_AUTH=1
    [[ "$HAS_SIGNIN" == "true" ]] && DEFAULT_AUTH=3
    read -p "Select [default: $DEFAULT_AUTH]: " AUTH_MODE
    AUTH_MODE="${AUTH_MODE:-$DEFAULT_AUTH}"
    JWT_TOKEN=""
    if [[ "$AUTH_MODE" == "2" ]]; then
        while [[ -z "$JWT_TOKEN" ]]; do
            read -p "Paste the contents of your .tk file (Token): " JWT_TOKEN
        done
    elif [[ "$AUTH_MODE" == "3" && "$HAS_SIGNIN" == "true" ]]; then
        AUTH_MODE="3"
    else
        AUTH_MODE="1"
    fi

    RANDOM_KEY="CC_$(tr -dc A-Za-z0-9 </dev/urandom | head -c 20)"

    # On a reinstall, pressing Enter keeps the saved answer.
    DEFAULT_NAME="$(json_get "$BRIDGE_CONFIG" printer_name)"
    DEFAULT_NAME="${DEFAULT_NAME:-Klipper-Printer}"
    read -p "Enter a display name for your printer [default: $DEFAULT_NAME]: " PRINTER_NAME
    PRINTER_NAME="${PRINTER_NAME:-$DEFAULT_NAME}"

    echo -e "\n${C_CYAN}Select Printer Model Profile:${C_RESET}"
    echo "  (The cloud keeps the model from the FIRST registration of a device. Multi-colour models show a"
    echo "   Happy Hare MMU (ERCF, Tradrack...) as CFS slots: gate 0 = T1A, gate 4 = T2A ...)"
    echo "  [1]  K2 Plus        (multi-colour/CFS; all flagship controls)"
    echo "  [2]  K2 Pro         (multi-colour/CFS)"
    echo "  [3]  K2             (multi-colour/CFS)"
    echo "  [4]  Creality Hi    (multi-colour/CFS)"
    echo "  [5]  SPARKX i7      (multi-colour/CFS)"
    echo "  [6]  K1 Max         (high-speed Klipper controls)"
    echo "  [7]  K1C"
    echo "  [8]  K1"
    echo "  [9]  Ender-3 V3 KE  (bed-slinger)"
    echo "  [10] Ender-3 V3"
    echo "  [11] Ender-3 S1 Pro"
    echo "  [12] Custom model name (exactly as Creality Cloud spells it)"
    SAVED_MODEL="$(json_get "$BRIDGE_CONFIG" printer_model)"
    if [[ -n "$SAVED_MODEL" ]]; then
        read -p "Select profile [default: keep $SAVED_MODEL]: " MODEL_CHOICE
        MODEL_CHOICE="${MODEL_CHOICE:-keep}"
    else
        read -p "Select profile [default: 1]: " MODEL_CHOICE
    fi
    case "${MODEL_CHOICE:-1}" in
        keep) PRINTER_MODEL="$SAVED_MODEL" ;;
        1) PRINTER_MODEL="K2 Plus" ;;
        2) PRINTER_MODEL="K2 Pro" ;;
        3) PRINTER_MODEL="K2" ;;
        4) PRINTER_MODEL="Creality Hi" ;;
        5) PRINTER_MODEL="SPARKX i7" ;;
        6) PRINTER_MODEL="K1 Max" ;;
        7) PRINTER_MODEL="K1C" ;;
        8) PRINTER_MODEL="K1" ;;
        9) PRINTER_MODEL="Ender-3 V3 KE" ;;
        10) PRINTER_MODEL="Ender-3 V3" ;;
        11) PRINTER_MODEL="Ender-3 S1 Pro" ;;
        12) read -p "Enter exact custom model string: " PRINTER_MODEL ;;
        *) PRINTER_MODEL="K2 Plus" ;;
    esac

    DEFAULT_MOONRAKER="$(json_get "$BRIDGE_CONFIG" moonraker_url)"
    DEFAULT_MOONRAKER="${DEFAULT_MOONRAKER:-http://127.0.0.1:7125}"
    read -p "Enter local Moonraker URL [default: $DEFAULT_MOONRAKER]: " MOONRAKER_URL
    MOONRAKER_URL="${MOONRAKER_URL:-$DEFAULT_MOONRAKER}"
    case "$MOONRAKER_URL" in *://*) ;; *) MOONRAKER_URL="http://$MOONRAKER_URL" ;; esac

    VIDEO_ENABLED="false"
    VIDEO_RELAY_URL="http://127.0.0.1:8555/control"
    BRIDGE_RELAY_SECRET=""

    if [[ "$INSTALL_MODE" == "2" ]]; then
        VIDEO_ENABLED="true"
        VIDEO_RELAY_URL="http://127.0.0.1:8555/control"
        BRIDGE_RELAY_SECRET="$RELAY_SECRET"
    elif [[ "$INSTALL_MODE" == "1" ]]; then
        SAVED_RELAY_URL="$(json_get "$BRIDGE_CONFIG" video_relay_url)"
        SAVED_RELAY_IP=""
        if [[ -n "$(json_get "$BRIDGE_CONFIG" video_enabled)" ]] && ! is_loopback_url "$SAVED_RELAY_URL"; then
            SAVED_RELAY_IP="$(url_host "$SAVED_RELAY_URL")"
        fi
        if [[ -n "$SAVED_RELAY_IP" ]]; then
            read -p "Are you running a Remote Video Relay VM on another IP? (Y/n): " HAS_REMOTE_VID
            HAS_REMOTE_VID="${HAS_REMOTE_VID:-y}"
        else
            read -p "Are you running a Remote Video Relay VM on another IP? (y/N): " HAS_REMOTE_VID
        fi
        if [[ "$HAS_REMOTE_VID" =~ ^[Yy]$ ]]; then
            VIDEO_ENABLED="true"
            read -p "Enter Remote Video Relay IP ${SAVED_RELAY_IP:+[default: $SAVED_RELAY_IP] }(e.g., 192.168.128.230): " REMOTE_VID_IP
            if [[ -z "$REMOTE_VID_IP" && -n "$SAVED_RELAY_IP" ]]; then
                VIDEO_RELAY_URL="$SAVED_RELAY_URL"
            else
                VIDEO_RELAY_URL="http://${REMOTE_VID_IP}:8555/control"
            fi
            # An empty answer leaves a saved secret as it is.
            read -p "Enter the relay secret printed by the relay node's installer${SAVED_RELAY_IP:+ [Enter keeps the saved one]}: " BRIDGE_RELAY_SECRET
        fi
    fi

    install_bridge_packages

    fetch_file "bridge/creality_master_bridge.py" "$INSTALL_DIR/bridge/creality_master_bridge.py"
    fetch_file "bridge/creality_login.py" "$INSTALL_DIR/bridge/creality_login.py"

    # Reinstalls merge into the existing config, so a working tb_token and any custom settings
    # (LED macros etc.) survive even if the new sign-in fails. Keep a copy of the old file too.
    if [[ -f "$BRIDGE_CONFIG" ]]; then
        cp -p "$BRIDGE_CONFIG" "$BRIDGE_CONFIG.preinstall.bak"
        chmod 600 "$BRIDGE_CONFIG.preinstall.bak"
    fi
    CONFIG_KEYS="?tb_token broker moonraker_url printer_name printer_model video_enabled video_relay_url"
    CONFIG_KEYS+=" ?led_on_gcode ?led_off_gcode ?auto_clear_seconds ?auto_clear_errors"
    [[ -n "$JWT_TOKEN" ]] && CONFIG_KEYS+=" jwt_token"
    [[ -n "$BRIDGE_RELAY_SECRET" ]] && CONFIG_KEYS+=" video_relay_secret"
    JV_tb_token="$RANDOM_KEY" JV_jwt_token="$JWT_TOKEN" JV_broker="mqtt.crealitycloud.com" \
    JV_moonraker_url="$MOONRAKER_URL" JV_printer_name="$PRINTER_NAME" JV_printer_model="$PRINTER_MODEL" \
    JR_video_enabled="$VIDEO_ENABLED" JV_video_relay_url="$VIDEO_RELAY_URL" JV_video_relay_secret="$BRIDGE_RELAY_SECRET" \
    JV_led_on_gcode="" JV_led_off_gcode="" JR_auto_clear_seconds="8" JR_auto_clear_errors="false" \
        write_json "$BRIDGE_CONFIG" $CONFIG_KEYS
    chown -R $CURRENT_USER:$CURRENT_USER "$INSTALL_DIR"

    if [[ "$AUTH_MODE" == "1" ]]; then
        echo -e "\n${C_CYAN}[*] Signing in to Creality Cloud...${C_RESET}"
        sudo -u $CURRENT_USER python3 "$INSTALL_DIR/bridge/creality_login.py" --config "$BRIDGE_CONFIG" --no-restart-hint || {
            echo -e "${C_YELLOW}[!] Sign-in did not finish. The service is still being installed; finish later with:${C_RESET}"
            echo "      python3 $INSTALL_DIR/bridge/creality_login.py --config $INSTALL_DIR/bridge/config.json"
            echo "      sudo systemctl restart creality_bridge.service"
        }
    fi

    echo -e "${C_YELLOW}[*] Registering creality_bridge.service...${C_RESET}"
    tee /etc/systemd/system/creality_bridge.service > /dev/null << EOF
[Unit]
Description=Creality Cloud Telemetry & Control Bridge
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$CURRENT_USER
WorkingDirectory=$INSTALL_DIR/bridge
ExecStart=/usr/bin/python3 $INSTALL_DIR/bridge/creality_master_bridge.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

    systemctl daemon-reload
    systemctl enable creality_bridge.service
    systemctl restart creality_bridge.service
    echo -e "${C_GREEN}[+] Creality Master Bridge installed and started!${C_RESET}"
    setup_picture_rule
fi

# ==============================================================================
# STEP B: Configure WebRTC Video Relay
# ==============================================================================
if [[ "$INSTALL_MODE" == "2" || "$INSTALL_MODE" == "3" ]]; then
    echo -e "\n${C_CYAN}--- WebRTC Video Relay Configuration ---${C_RESET}"

    SAVED_CAM_URL="$(json_get "$VIDEO_CONFIG" camera_url)"
    SAVED_ROT="$(json_get "$VIDEO_CONFIG" rotation)"
    SAVED_ROT="${SAVED_ROT:-0}"
    if [[ "$REPAIR_VIDEO" == "1" && -n "$SAVED_CAM_URL" ]]; then
        echo "Keeping the saved camera address and rotation."
        CAM_URL="$SAVED_CAM_URL"
        ROT_DEG="$SAVED_ROT"
    else
        DEFAULT_CAM_URL="http://127.0.0.1/webcam/?action=stream"
        if [[ -n "$SAVED_CAM_URL" ]]; then
            DEFAULT_CAM_URL="$SAVED_CAM_URL"
        elif [[ "$INSTALL_MODE" == "3" ]]; then
            read -p "Enter your Klipper Printer's IP address (e.g., 192.168.50.157): " PRINTER_IP
            DEFAULT_CAM_URL="http://${PRINTER_IP}/webcam/?action=stream"
        else
            DETECTED_STREAM=$(curl -s "http://127.0.0.1:7125/server/webcams/list" | grep -o '"/webcam/[^"]*"' | head -n 1 | tr -d '"')
            if [[ -n "$DETECTED_STREAM" ]]; then
                DEFAULT_CAM_URL="http://127.0.0.1${DETECTED_STREAM}"
            fi
        fi

        read -p "Enter Camera Stream URL [default: $DEFAULT_CAM_URL]: " CAM_URL
        CAM_URL="${CAM_URL:-$DEFAULT_CAM_URL}"
        case "$CAM_URL" in *://*) ;; *) CAM_URL="http://$CAM_URL" ;; esac

        case "$SAVED_ROT" in 90) DEFAULT_ROT=2 ;; 180) DEFAULT_ROT=3 ;; 270) DEFAULT_ROT=4 ;; *) DEFAULT_ROT=1 ;; esac
        echo -e "\n${C_CYAN}Select Camera Rotation:${C_RESET}"
        echo "  [1] 0 degrees   (No rotation)"
        echo "  [2] 90 degrees  (Counter-Clockwise)"
        echo "  [3] 180 degrees (Upside-down flip)"
        echo "  [4] 270 degrees (Clockwise)"
        read -p "Select rotation [default: $DEFAULT_ROT]: " ROT_CHOICE
        case "${ROT_CHOICE:-$DEFAULT_ROT}" in
            1) ROT_DEG=0 ;;
            2) ROT_DEG=90 ;;
            3) ROT_DEG=180 ;;
            4) ROT_DEG=270 ;;
            *) ROT_DEG=0 ;;
        esac
    fi

    # Save the answers before the long package install, so a failed install can be repaired
    # (--repair-video) without asking everything again.
    if [[ "$INSTALL_MODE" == "3" ]]; then
        # Remote node: reachable from the LAN, so /control requires the shared secret.
        # Keep an existing secret so already-configured bridges keep working after a reinstall.
        JV_camera_url="$CAM_URL" JR_rotation="$ROT_DEG" JV_bind_host="0.0.0.0" JV_control_secret="$RELAY_SECRET" \
            write_json "$VIDEO_CONFIG" camera_url rotation bind_host ?control_secret
    else
        if [[ "$REPAIR_VIDEO" == "1" ]]; then
            # Make sure both ends have video on and the same secret, keeping the bridge's if it has one.
            SAVED_SECRET="$(json_get "$BRIDGE_CONFIG" video_relay_secret)"
            RELAY_SECRET="${SAVED_SECRET:-$RELAY_SECRET}"
            JR_video_enabled="true" JV_video_relay_url="http://127.0.0.1:8555/control" JV_video_relay_secret="$RELAY_SECRET" \
                write_json "$BRIDGE_CONFIG" video_enabled ?video_relay_url video_relay_secret
        fi
        # Same box as the bridge: loopback only.
        JV_camera_url="$CAM_URL" JR_rotation="$ROT_DEG" JV_bind_host="127.0.0.1" JV_control_secret="$RELAY_SECRET" \
            write_json "$VIDEO_CONFIG" camera_url rotation bind_host control_secret
    fi
    chown -R $CURRENT_USER:$CURRENT_USER "$INSTALL_DIR"
    TOTAL_MEM_KB=$(grep MemTotal /proc/meminfo | awk '{print $2}')
    TOTAL_SWAP_KB=$(grep SwapTotal /proc/meminfo | awk '{print $2}')
    if [[ "$TOTAL_MEM_KB" -lt 2500000 && "$TOTAL_SWAP_KB" -lt 1000000 ]]; then
        echo -e "${C_YELLOW}[*] Low RAM detected. Creating 2GB safety swapfile...${C_RESET}"
        if [[ ! -f /swapfile ]]; then
            fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048 &>/dev/null
            chmod 600 /swapfile
            mkswap /swapfile &>/dev/null
            swapon /swapfile
            echo '/swapfile none swap sw 0 0' | tee -a /etc/fstab > /dev/null
        fi
    fi

    install_video_packages
    install_video_files
    chown -R $CURRENT_USER:$CURRENT_USER "$INSTALL_DIR"

    echo -e "${C_YELLOW}[*] Registering creality_video.service...${C_RESET}"
    tee /etc/systemd/system/creality_video.service > /dev/null << EOF
[Unit]
Description=Creality Cloud WebRTC Video Relay
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$CURRENT_USER
WorkingDirectory=$INSTALL_DIR/video-relay
ExecStart=$INSTALL_DIR/video-relay/venv_video/bin/python3 $INSTALL_DIR/video-relay/webrtc_relay.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

    systemctl daemon-reload
    systemctl enable creality_video.service
    systemctl restart creality_video.service
    if [[ "$REPAIR_VIDEO" == "1" && "$INSTALL_MODE" == "2" ]]; then
        systemctl restart creality_bridge.service  # it reads its video settings at start
    fi
    echo -e "${C_GREEN}[+] Creality WebRTC Video Relay installed and started!${C_RESET}"
    if [[ "$INSTALL_MODE" == "3" ]]; then
        echo -e "\n${C_YELLOW}[!] Relay secret: $(json_get "$VIDEO_CONFIG" control_secret)${C_RESET}"
        echo    "    Enter this when installing the bridge on the printer (mode 1, remote relay)."
    fi
fi

echo -e "\n${C_CYAN}============================================================${C_RESET}"
echo -e "${C_GREEN} [+] INSTALLATION COMPLETE!${C_RESET}"
echo -e "     ${C_CYAN}Bridge Status :${C_RESET} sudo systemctl status creality_bridge.service"
echo -e "     ${C_CYAN}Video Status  :${C_RESET} sudo systemctl status creality_video.service"
echo -e "     ${C_CYAN}Check         :${C_RESET} sudo bash $0 --check"
echo -e "     ${C_CYAN}Update        :${C_RESET} sudo bash $0 --update"
echo -e "     ${C_CYAN}Uninstall     :${C_RESET} sudo bash $0 --uninstall"
echo -e "${C_CYAN}============================================================${C_RESET}"