#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only health check for CrealityBridge. Changes nothing and sends nothing to anyone.

    python3 ~/CrealityBridge/bridge/creality_check.py

The report leaves out tokens, secrets, names and full addresses, so it can be shared when asking for help.
Only the standard library is used, so it runs even when the installed packages are broken.
"""
import base64
import ipaddress
import json
import os
import platform
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
BRIDGE_CONFIG = os.path.join(BASE, "config.json")
VIDEO_DIR = os.path.join(ROOT, "video-relay")
VIDEO_CONFIG = os.path.join(VIDEO_DIR, "video_config.json")
VENV_PY = os.path.join(VIDEO_DIR, "venv_video", "bin", "python3")
PROBLEMS = []


def ok(text):
    print(f"  [ OK ] {text}")


def info(text):
    print(f"  [ -- ] {text}")


def bad(text, fix=""):
    PROBLEMS.append(text)
    print(f"  [FAIL] {text}")
    if fix:
        print(f"         -> {fix}")


def run(cmd, timeout=10):
    """(exit code, stdout, stderr); code None if the command couldn't run."""
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        return p.returncode, p.stdout.decode("utf-8", "replace").strip(), p.stderr.decode("utf-8", "replace").strip()
    except Exception:
        return None, "", ""


def load(path):
    """Config as a dict, or None if missing. A broken or unreadable file is reported."""
    if not os.path.exists(path):
        return None
    name = os.path.relpath(path, ROOT)
    try:
        with open(path) as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
        raise ValueError
    except PermissionError:
        bad(f"{name} can't be read by this user", "run this as the user that installed the bridge")
    except Exception:
        bad(f"{name} is damaged (not valid JSON)", "rerun the installer")
    return {}


def with_scheme(url):
    url = str(url or "").strip()
    return url if "://" in url else "http://" + url


def where(url):
    """What kind of address this is, without giving the address away."""
    try:
        host = urllib.parse.urlsplit(with_scheme(url)).hostname or ""
    except ValueError:
        return "an invalid address"
    if host == "localhost":
        return "this device"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "a hostname" if host else "an invalid address"
    return "this device" if ip.is_loopback else "a local network address" if ip.is_private else "a public address"


def is_local(url):
    return where(url) == "this device"


def why(exc):
    """Short reason without the URL or address in it."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, (socket.timeout, TimeoutError)):
        return "timed out"
    if isinstance(reason, ConnectionRefusedError):
        return "connection refused"
    return type(reason).__name__


def get_json(url, timeout=5):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def port_open(host, port, timeout=5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def service(name):
    code, state, _ = run(["systemctl", "is-active", name])
    if code is None:
        info(f"{name}: can't tell (no systemd here)")
    elif state == "active":
        ok(f"{name} is running")
    else:
        bad(f"{name} is {state or 'not running'}", f"see why with: sudo journalctl -u {name} -n 50")


def check_system():
    print("\nSystem")
    distro = ""
    try:
        with open("/etc/os-release") as f:
            distro = next((line.split("=", 1)[1].strip().strip('"') for line in f if line.startswith("PRETTY_NAME=")), "")
    except OSError:
        pass
    info(f"{distro or platform.system()}, {platform.machine()}, Python {platform.python_version()}")
    git = ["git", "-c", f"safe.directory={ROOT}", "-C", ROOT]
    code, commit, _ = run(git + ["log", "-1", "--format=%h %cs"])
    if code == 0:
        _, changed, _ = run(git + ["status", "--porcelain", "--untracked-files=no"])
        info(f"CrealityBridge {commit}" + (" (with local edits)" if changed else ""))
    else:
        info("CrealityBridge version unknown (not a git checkout)")


def jwt_days(jwt):
    try:
        part = jwt.split(".")[1]
        exp = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))).get("exp")
        return (exp - time.time()) / 86400 if exp else None
    except Exception:
        return None


def check_bridge(cfg):
    print("\nBridge")
    service("creality_bridge.service")

    token = str(cfg.get("tb_token") or "")
    if token and not token.startswith("CC_"):
        ok("Signed in to Creality Cloud (saved sign-in found; not tested against the cloud)")
    elif cfg.get("jwt_token"):
        info("A key is saved, but the cloud hasn't accepted it yet")
    else:
        bad("Not signed in to Creality Cloud",
            "python3 ~/CrealityBridge/bridge/creality_login.py --config ~/CrealityBridge/bridge/config.json")
    days = jwt_days(str(cfg.get("jwt_token") or ""))
    if days is not None and days < 0:
        info("The sign-in key has expired. That is normal; sign in again only if the app shows the printer offline")

    moon = with_scheme(cfg.get("moonraker_url") or "http://127.0.0.1:7125").rstrip("/")
    try:
        klippy = get_json(moon + "/server/info").get("result", {}).get("klippy_state", "unknown")
        ok(f"Moonraker answers (on {where(moon)})")
        if klippy == "ready":
            ok("Klipper is ready")
        else:
            bad(f"Klipper is '{klippy}'", "check the error shown in Mainsail/Fluidd")
    except Exception as e:
        hint = "check moonraker_url in bridge/config.json"
        if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403):
            hint = "add this device to trusted_clients in moonraker.conf"
        bad(f"Moonraker doesn't answer (on {where(moon)}): {why(e)}", hint)

    try:
        port = int(cfg.get("mqtt_port", 1883))
    except (TypeError, ValueError):
        port = 1883
    if port_open(str(cfg.get("broker") or "mqtt.crealitycloud.com"), port):
        ok("Creality's server can be reached")
    else:
        bad("Creality's server can't be reached", f"check the internet connection, and that port {port} isn't blocked")


def check_camera(url):
    """Read the start of the stream and look for a JPEG, the only thing the relay can use."""
    url = with_scheme(url)
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            kind = r.headers.get_content_type()
            data, deadline = b"", time.time() + 8
            while b"\xff\xd8" not in data and len(data) < 400_000 and time.time() < deadline:
                chunk = r.read(1024)
                if not chunk:
                    break
                data += chunk
    except Exception as e:
        bad(f"Camera doesn't answer (on {where(url)}): {why(e)}", "check camera_url in video-relay/video_config.json")
        return
    if b"\xff\xd8" in data and kind.startswith("multipart/"):
        ok(f"Camera is sending pictures (on {where(url)})")
    elif b"\xff\xd8" in data:
        bad("Camera address gives a single picture, not a live stream", "use the stream address (usually ends in ?action=stream)")
    else:
        bad(f"Camera address answers, but not with an MJPEG stream (it sent {kind})",
            "use the MJPEG stream address (usually ends in ?action=stream)")


def check_video(vcfg, bridge):
    print("\nVideo")
    service("creality_video.service")
    repair = "sudo bash ~/CrealityBridge/install.sh --repair-video"
    if not os.path.exists(VENV_PY):
        bad("Video packages are not installed", repair)
    else:
        code, out, err = run([VENV_PY, "-c",
                              "import aiortc, aiohttp, websocket, cv2, numpy, av\n"
                              "av.CodecContext.create('libx264', 'w')\n"
                              "print('aiortc', aiortc.__version__, '/ av', av.__version__, '/ numpy', numpy.__version__)"],
                             timeout=90)
        if code == 0:
            ok(f"Video packages work ({out})")
        elif code is None:
            bad("Video packages could not be tested (took too long or wouldn't start)", repair)
        else:
            bad("Video packages are broken: " + (err.splitlines()[-1] if err else "unknown error")[:160], repair)
    if not os.path.exists(os.path.join(VIDEO_DIR, "signaling_channel.py")):
        bad("signaling_channel.py is missing", repair)

    if port_open("127.0.0.1", 8555):
        ok("Video relay is listening")
    else:
        bad("Video relay isn't listening on port 8555", "sudo journalctl -u creality_video.service -n 50")
    if bridge and is_local(bridge.get("video_relay_url") or "http://127.0.0.1:8555/control"):
        if not bridge.get("video_enabled"):
            bad("Video is installed here but turned off in the bridge", repair)
        if vcfg.get("control_secret") and vcfg.get("control_secret") != bridge.get("video_relay_secret"):
            bad("The bridge and the video relay have different secrets, so the stream can't start", repair)
    check_camera(vcfg.get("camera_url") or "http://127.0.0.1/webcam/?action=stream")


def main():
    print("CrealityBridge check (tokens, names and addresses are left out, so this is OK to share)")
    check_system()
    bridge, video = load(BRIDGE_CONFIG), load(VIDEO_CONFIG)
    if bridge is not None:
        check_bridge(bridge)
    if video is not None:
        check_video(video, bridge)
    elif bridge and bridge.get("video_enabled"):
        print("\nVideo")
        relay = with_scheme(bridge.get("video_relay_url") or "http://127.0.0.1:8555/control")
        if is_local(relay):
            bad("Video is turned on, but its setup never finished", "sudo bash ~/CrealityBridge/install.sh --repair-video")
        else:
            parts = urllib.parse.urlsplit(relay)
            if port_open(parts.hostname or "", parts.port or 80):
                ok("The remote video relay can be reached (run this check there too)")
            else:
                bad("The remote video relay can't be reached", "check that machine is on, and run this check there")
    if bridge is None and video is None:
        print()
        bad("Nothing is installed here yet", "sudo bash ~/CrealityBridge/install.sh")

    print()
    if PROBLEMS:
        print(f"{len(PROBLEMS)} problem(s) found:")
        for p in PROBLEMS:
            print(f"  - {p}")
        return 1
    print("No problems found.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
