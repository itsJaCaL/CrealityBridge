# -*- coding: utf-8 -*-
import json, time, requests, threading, os, sys, uuid, random, socket, subprocess, traceback, re, io, gzip, shutil, tempfile
import ctypes, ctypes.util, ipaddress, zlib, hashlib
from urllib.parse import urljoin, urlsplit, unquote
import urllib3
import paho.mqtt.client as mqtt

# --- CONFIGURATION ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATE_CACHE_PATH = os.path.join(BASE_DIR, "state_cache.json")

with open(CONFIG_PATH, "r") as f:
    CONFIG = json.load(f)

TB_TOKEN = CONFIG.get("tb_token", "")
JWT_TOKEN = CONFIG.get("jwt_token", "")
BROKER = CONFIG.get("broker", "mqtt.crealitycloud.com")
MOONRAKER = (CONFIG.get("moonraker_url") or "http://127.0.0.1:7125").strip().rstrip("/")
if "://" not in MOONRAKER:
    # People often type just the IP (e.g. 192.168.1.160); requests needs the scheme.
    MOONRAKER = "http://" + MOONRAKER
PRINTER_NAME = CONFIG.get("printer_name", "Larry")
PRINTER_MODEL = CONFIG.get("printer_model", "Ender-3 S1 Pro")
VIDEO_ENABLED = bool(CONFIG.get("video_enabled", False))
VIDEO_RELAY_URL = CONFIG.get("video_relay_url", "http://127.0.0.1:8555/control")
VIDEO_RELAY_SECRET = CONFIG.get("video_relay_secret", "")
# The cloud app's "LED" button. Empty = do nothing (it used to drive the part fan).
# Examples: "SET_LED LED=chamber WHITE=1" / "SET_PIN PIN=caselight VALUE=1"
LED_ON_GCODE = CONFIG.get("led_on_gcode", "")
LED_OFF_GCODE = CONFIG.get("led_off_gcode", "")
# Seconds after complete/cancelled before the bridge resets Klipper's print state for the cloud UI.
AUTO_CLEAR_SECONDS = float(CONFIG.get("auto_clear_seconds", 8))
# Klipper "error" states are left alone by default so you can read them in Mainsail/Fluidd.
AUTO_CLEAR_ERRORS = bool(CONFIG.get("auto_clear_errors", False))
# Creality's broker only listens on plain 1883 today; these exist in case that changes.
MQTT_PORT = int(CONFIG.get("mqtt_port", 1883))
MQTT_TLS = bool(CONFIG.get("mqtt_tls", False))
# Multi-colour: "auto" shows a Happy Hare MMU (ERCF, Tradrack, ...) to Creality Cloud as CFS units of
# 4 slots each (gate 0 = T1A, gate 4 = T2A, ...) and applies the cloud's slot mapping. "off" disables it.
CFS_MODE = str(CONFIG.get("cfs_mode", "auto")).lower()
# Calibrate before printing: G-code run before a cloud print when "calibrate" (enableSelfTest) is ticked in the
# Creality app/website or the Uploader plugin. Empty = the option is not offered. Example: "G28\nBED_MESH_CALIBRATE"
SELF_TEST_GCODE = str(CONFIG.get("self_test_gcode", "") or "").strip()
# Creality Print / app fan sliders for the case (chamber) and auxiliary fans. {speed} = 0.00-1.00, {pct} = 0-100.
# Empty = slider does nothing. Example: "SET_FAN_SPEED FAN=chamber_fan SPEED={speed}"
CASE_FAN_GCODE = str(CONFIG.get("case_fan_gcode", "") or "").strip()
AUX_FAN_GCODE = str(CONFIG.get("aux_fan_gcode", "") or "").strip()
# Speed % used for Creality's "Silent" speed mode.
SILENT_SPEED_PCT = int(CONFIG.get("silent_speed_pct", 50))

# Cloud downloads. The limits count real bytes, for the file as sent and again once it is unzipped.
MB = 1024 * 1024
MAX_DOWNLOAD_BYTES = int(CONFIG.get("max_download_mb", 1024)) * MB
MAX_UNZIPPED_BYTES = int(CONFIG.get("max_unzipped_mb", 4096)) * MB
MIN_FREE_BYTES = 100 * MB  # a download never leaves the storage with less than this
MAX_REDIRECTS = 5
TEMP_PREFIX = ".cc_dl_"
# Other sites are only noted in the log: Creality may use different ones in each region.
KNOWN_DOWNLOAD_SITES = ["crealitycloud.com", "crealitycloud.cn", "creality.com"]

def site_list(value):
    """allowed_download_sites -> bare lower-case host names. Takes a list or "a.com, b.com"."""
    items = value.split(",") if isinstance(value, str) else (value or [])
    hosts = [re.sub(r"^(https?://)?(\*\.)?", "", str(i).strip().lower()).split("/")[0] for i in items]
    return [h for h in hosts if h]

# Empty = any public https site. Otherwise only these sites and their subdomains.
ALLOWED_DOWNLOAD_SITES = site_list(CONFIG.get("allowed_download_sites"))

# Polls (about 2 s apart) Moonraker may miss before the cloud is told the printer isn't printing.
OFFLINE_AFTER_POLLS = 3

# --- GLOBALS ---
CURRENT_PRINT_ID = ""
PRINT_START_TIME = 0
CLOUD_PRINT_URL = ""
IS_DOWNLOADING = False
DOWNLOAD_LOCK_TIME = 0
CURRENT_FAN_STATE = 0
CURRENT_LED_STATE = 0
ACTIVE_LIVESTREAM = 0
ACTIVE_JWT_TOKEN = JWT_TOKEN
LAST_LOGGED_STATE = None
LAST_ATTR_PAYLOAD = ""
# The cloud sends "enableSelfTest" as its own command just before the print command.
SELF_TEST = {"on": False, "t": 0}
# The app, website and Uploader send it within a second of the print, so a short window keeps a tick
# from carrying over to a later print sent without it. Each print uses it up.
SELF_TEST_WINDOW = 60

def log(msg):
    print(msg, flush=True)

SECRET_KEYS = {"token", "jwtToken", "tbToken", "jwt_token", "tb_token", "accessToken"}

def mask(secret):
    """Never log any part of a secret, only whether one is set."""
    return "<redacted>" if secret else "<empty>"

def redact(obj):
    """Copy of obj with any credential-looking fields masked, safe to log."""
    if isinstance(obj, dict):
        return {k: (mask(v) if k in SECRET_KEYS else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    if isinstance(obj, str) and "://" in obj:
        return redact_url_in(obj)
    return obj

def save_config():
    """Write CONFIG atomically, readable only by the bridge's user."""
    tmp = CONFIG_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as cf:
        json.dump(CONFIG, cf, indent=4)
    os.replace(tmp, CONFIG_PATH)

def safe_url(url):
    """Download links are often pre-signed; never log the query string."""
    return str(url).split("?")[0]

def redact_url_in(text):
    """Strip query strings from any URLs inside free text (e.g. exception messages)."""
    # Covers full URLs and the bare "/path?query" form requests uses in its error messages.
    return re.sub(r"((?:https?://|/)[^\s?'\"]*)\?[^\s'\")]*", r"\1?<redacted>", str(text))

SAFE_OBJECT_NAME = re.compile(r"[\w.\-]+")  # use with fullmatch()

def as_temp(val):
    """Cloud temperature value -> number for M104/M140, or None if it isn't one."""
    try:
        t = float(val)
    except (TypeError, ValueError):
        return None
    return int(t) if t == int(t) else round(t, 1)

class StreamingMultipart:
    """multipart/form-data body that streams a file from disk instead of holding it in RAM."""

    def __init__(self, field, filename, path, fields=None):
        boundary = uuid.uuid4().hex
        self.content_type = f"multipart/form-data; boundary={boundary}"
        head = ""
        for k, v in (fields or {}).items():
            head += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'
        head += (f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
                 f'Content-Type: application/octet-stream\r\n\r\n')
        tail = f"\r\n--{boundary}--\r\n".encode()
        self._parts = [io.BytesIO(head.encode()), open(path, "rb"), io.BytesIO(tail)]
        self._len = len(head.encode()) + os.path.getsize(path) + len(tail)

    def __len__(self):
        return self._len

    def read(self, size=-1):
        out = b""
        while self._parts and (size < 0 or len(out) < size):
            chunk = self._parts[0].read(-1 if size < 0 else size - len(out))
            if chunk:
                out += chunk
            else:
                self._parts.pop(0).close()
        return out

    def __iter__(self):
        while True:
            chunk = self.read(1024 * 1024)
            if not chunk:
                return
            yield chunk

    def close(self):
        for p in self._parts:
            p.close()
        self._parts = []

_LAYER_META = {}

def get_layer_meta(filename):
    """Layer heights for a G-code file from Moonraker's metadata (cached per file)."""
    if not filename:
        return {}
    if filename in _LAYER_META:
        return _LAYER_META[filename]
    try:
        r = requests.get(f"{MOONRAKER}/server/files/metadata", params={"filename": filename}, timeout=2)
        if r.status_code != 200:
            return {}
        m = r.json().get("result", {})
    except Exception:
        return {}  # don't cache a failed lookup
    meta = {}
    try:
        lh = float(m.get("layer_height") or 0)
        if lh > 0:
            meta["layer_height"] = lh
            meta["first_layer_height"] = float(m.get("first_layer_height") or lh)
            if m.get("object_height"):
                meta["object_height"] = float(m["object_height"])
        if m.get("layer_count"):
            meta["layer_count"] = int(m["layer_count"])  # the slicer's own count wins
    except (TypeError, ValueError):
        meta = {}
    _LAYER_META[filename] = meta
    return meta

def layer_at_z(z, meta):
    lh = meta.get("layer_height", 0.2)
    first = meta.get("first_layer_height", lh)
    if z <= first + 0.01:
        return 1
    return int(round((z - first) / lh)) + 1

def load_state_cache():
    global CURRENT_PRINT_ID, PRINT_START_TIME, CLOUD_PRINT_URL
    try:
        if os.path.exists(STATE_CACHE_PATH):
            with open(STATE_CACHE_PATH, "r") as f:
                st = json.load(f)
                CURRENT_PRINT_ID = st.get("printId", "")
                PRINT_START_TIME = st.get("printStartTime", 0)
                CLOUD_PRINT_URL = st.get("cloudPrintUrl", "")
                if CURRENT_PRINT_ID:
                    log(f"[*] Restored active printId from cache: {CURRENT_PRINT_ID}")
    except Exception as e:
        log(f"[-] State cache load error: {e}")

def save_state_cache():
    try:
        with open(STATE_CACHE_PATH, "w") as f:
            json.dump({
                "printId": CURRENT_PRINT_ID,
                "printStartTime": PRINT_START_TIME,
                "cloudPrintUrl": CLOUD_PRINT_URL
            }, f)
    except Exception:
        pass

def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

def moonraker_post(endpoint, payload=None, timeout=5):
    try:
        return requests.post(f"{MOONRAKER}{endpoint}", json=payload or {}, timeout=timeout)
    except Exception:
        return None

def send_gcode(cmd):
    return moonraker_post("/printer/gcode/script", {"script": cmd})

def clear_finished_state(state):
    """Put Klipper back to standby after a print so the cloud app shows the printer free.
    SDCARD_RESET_FILE does that on its own. CLEAR_PAUSE is only sent after an error, where a
    pause can still be set: Happy Hare's CLEAR_PAUSE closes any popup on screen, which would
    close a macro's end-of-print question before anyone could answer it."""
    send_gcode("SDCARD_RESET_FILE")
    if state == "error":
        send_gcode("CLEAR_PAUSE")


# The cloud print being started right now (download, upload, calibrate), or None. Only one at a time.
START_JOB = None
START_LOCK = threading.Lock()
# What the newest printId replaced, so a refused print can give the running one its details back.
PREV_PRINT = {}

def print_state():
    """Klipper's print state, or None if Moonraker couldn't be asked."""
    try:
        r = requests.get(f"{MOONRAKER}/printer/objects/query?print_stats", timeout=3)
        r.raise_for_status()
        return r.json()["result"]["status"]["print_stats"].get("state")
    except Exception:
        return None

class PrinterBusy(Exception):
    pass

def ready_for_new_print(job):
    """Clear a finished print's state before starting another. SDCARD_RESET_FILE also STOPS a running
    print, so it must never be sent unless Klipper says nothing is printing or paused."""
    if job.get("cancel"):
        raise SendCancelled()
    state = print_state()
    if state is None:
        raise PrinterBusy("couldn't check whether the printer is already printing")
    if state in ("printing", "paused"):
        raise PrinterBusy(f"the printer is already {state}")
    send_gcode("SDCARD_RESET_FILE")
    time.sleep(0.5)

def begin_start():
    """Claim the single print-start slot. Returns the job, or None if the printer is busy."""
    global START_JOB
    with START_LOCK:
        if START_JOB is not None or print_state() in ("printing", "paused"):
            return None
        START_JOB = {"cancel": False}
        return START_JOB

def end_start(started):
    """Release the slot. After a successful start, Klipper gets a while to report "printing"."""
    global START_JOB, IS_DOWNLOADING, DOWNLOAD_LOCK_TIME
    DOWNLOAD_LOCK_TIME = time.time()
    IS_DOWNLOADING = bool(started)
    with START_LOCK:
        START_JOB = None

def refuse_start(client, what, why="the printer is already busy with another print"):
    """Ignore a print that can't be started, and keep the details of one that is already running or starting."""
    global CURRENT_PRINT_ID, PRINT_START_TIME, IS_DOWNLOADING, LAST_ATTR_PAYLOAD
    log(f"[!] Ignoring {what}: {why}.")
    if PREV_PRINT and time.time() - PREV_PRINT["t"] < 60:
        CURRENT_PRINT_ID, PRINT_START_TIME = PREV_PRINT["id"], PREV_PRINT["start"]
        save_state_cache()
        client.publish("v1/devices/me/attributes", json.dumps({
            "printId": CURRENT_PRINT_ID, "printStartTime": str(PRINT_START_TIME) if PRINT_START_TIME else ""}))
    PREV_PRINT.clear()
    if START_JOB is None:
        IS_DOWNLOADING = False
    LAST_ATTR_PAYLOAD = ""

def take_self_test():
    """True once if calibrate was ticked for this print (and a calibrate G-code is set)."""
    wanted = SELF_TEST["on"] and time.time() - SELF_TEST["t"] < SELF_TEST_WINDOW
    SELF_TEST["on"] = False
    return bool(wanted and SELF_TEST_GCODE)

def start_print(filename):
    """Start a file that is already on the printer. Returns False only if Moonraker refused it."""
    res = moonraker_post("/printer/print/start", {"filename": filename})
    if res is not None and res.status_code != 200:
        log(f"[-] Moonraker refused to start '{filename}' (HTTP {res.status_code}).")
        return False
    return True

def run_self_test():
    """Run the calibrate G-code and wait for it to finish (Moonraker answers when Klipper is done)."""
    log(f"[*] Calibrate before print: {SELF_TEST_GCODE!r}")
    res = moonraker_post("/printer/gcode/script", {"script": SELF_TEST_GCODE}, timeout=3600)
    if res is None or res.status_code != 200:
        log(f"[-] Calibrate G-code failed ({'no answer' if res is None else res.status_code}); printing anyway.")
        return False
    log("[+] Calibrate done.")
    return True

# --- MULTI-COLOUR (Happy Hare MMU shown to the cloud as a CFS) ---
_NAMED_COLORS = {"white": "FFFFFF", "black": "000000", "red": "FF0000", "green": "00FF00", "blue": "0000FF",
                 "yellow": "FFFF00", "orange": "FFA500", "purple": "800080", "pink": "FFC0CB", "grey": "808080",
                 "gray": "808080", "cyan": "00FFFF", "magenta": "FF00FF", "brown": "8B4513", "silver": "C0C0C0"}

def hh_color(value):
    """Happy Hare gate colour -> RRGGBB. It may be RRGGBB, RRGGBBAA (alpha last), with or
    without '#', or a colour name. Returns '' if unknown."""
    v = str(value or "").strip().lstrip("#").lower()
    if v in _NAMED_COLORS:
        return _NAMED_COLORS[v]
    v = re.sub(r"[^0-9a-f]", "", v)
    if len(v) == 3:
        v = "".join(c * 2 for c in v)
    return v[:6].upper() if len(v) in (6, 8) else ""

def get_mmu_gates():
    """Gates of a Happy Hare MMU as [{gate, loaded, known, material, color, name, vendor, temp, ...}]; [] if none.
    known = there is something to show: filament in the gate, or a material set for it (in Happy Hare or the app)."""
    if CFS_MODE == "off":
        return []
    fields = ("num_gates,gate_status,gate_color,gate_material,gate_filament_name,gate_vendor,gate_temperature,gate,filament,"
              "endless_spool_enabled,endless_spool_groups")
    try:
        res = requests.get(f"{MOONRAKER}/printer/objects/query?mmu={fields}", timeout=3)
        mmu = (res.json().get("result", {}).get("status", {}) or {}).get("mmu") or {}
    except Exception:
        return []
    count = int(mmu.get("num_gates") or 0)
    current = int(mmu.get("gate") if mmu.get("gate") is not None else -1)
    loaded_now = str(mmu.get("filament") or "").lower() == "loaded"

    def at(key, i, default=""):
        arr = mmu.get(key) or []
        return arr[i] if i < len(arr) and arr[i] is not None else default

    endless = bool(mmu.get("endless_spool_enabled"))
    gates = []
    for g in range(count):
        material = str(at("gate_material", g)).strip()
        status = int(at("gate_status", g, 0) or 0)  # Happy Hare: -1 unknown, 0 empty, 1/2 loaded
        gates.append({"gate": g, "loaded": status > 0, "known": status > 0 or bool(material), "material": material,
                      "color": hh_color(at("gate_color", g)),
                      "name": str(at("gate_filament_name", g)).strip(), "vendor": str(at("gate_vendor", g)).strip(),
                      "temp": int(at("gate_temperature", g, 0) or 0), "selected": loaded_now and g == current,
                      "group": at("endless_spool_groups", g, g), "endless": endless})
    return gates

_CFS_PRESENCE = {"t": 0, "attrs": {}}

def cfs_presence():
    """Device properties the Creality app and website read to decide whether to draw a CFS
    (cfsConnect, which they rename cfsInsert, plus multicolor). Re-checked every 30 s."""
    now = time.time()
    if now - _CFS_PRESENCE["t"] >= 30:
        gates = get_mmu_gates()
        _CFS_PRESENCE["t"] = now
        if gates:
            sig = json.dumps(gates, sort_keys=True)
            old = _CFS_PRESENCE["attrs"]
            changed = old.get("_sig") != sig
            _CFS_PRESENCE["attrs"] = {"cfsConnect": 1, "cfsInsert": 1, "multicolor": 1, "_sig": sig,
                                      "materialDetect": 1, "boxsInfo": build_boxs_info(gates),
                                      "cfsUpdateTime": int(now) if changed else old.get("cfsUpdateTime", int(now))}
        else:
            _CFS_PRESENCE["attrs"] = {"cfsConnect": 0, "cfsInsert": 0} if CFS_MODE != "off" else {}
    return {k: v for k, v in _CFS_PRESENCE["attrs"].items() if not k.startswith("_")}

def gate_to_slot(gate):
    return f"T{gate // 4 + 1}{chr(65 + gate % 4)}"

def slot_to_gate(slot):
    m = re.match(r"^T(\d+)([A-Z])$", str(slot or "").strip(), re.I)
    return (int(m.group(1)) - 1) * 4 + ord(m.group(2).upper()) - 65 if m else None

def build_cfs_list(gates):
    """Reply to Creality Print / the cloud asking {"cfsList": 1}, with the fields Creality Print's
    device page and send dialog read (filamentProgress 0-1, rfidState, selected, humidity, cfsTemp)."""
    boxes = []
    for b in range((len(gates) + 3) // 4):
        ports = []
        for g in gates[b * 4:b * 4 + 4]:
            on, shown = g["loaded"], g.get("known", g["loaded"])   # an empty gate with a material set is shown, as empty
            ports.append({"cId": gate_to_slot(g["gate"]), "filamentType": g["material"] if shown else "",
                          "filamentsColor": "#FF" + (g["color"] or "FFFFFF") if shown else "",
                          "filamentName": g["name"] or g["material"], "vendor": g["vendor"] or "Generic",
                          "percent": 100 if on else 0, "filamentProgress": 1 if on else 0,
                          "state": 1 if on else 0, "rfidState": 1 if on else 0, "rfid": "", "attach": on,
                          "selected": bool(g.get("selected")), "editStatus": 0, "remaining_length": 0})
        boxes.append({"id": b + 1, "sn": f"MMU-{b + 1}", "type": "MF003", "drierState": 0, "humidity": 0,
                      "cfsTemp": 0, "materialBinStatus": [], "portList": ports})
    # cfsName/type "MF003" = a standard CFS; the phone app needs the model code to draw the boxes.
    # Types matter: the phone app (Dart) casts strictly, so "selected"/"attach" must be true/false and
    # "otherCfs" a string (or absent). One wrong type and it drops the whole list and shows its CFS ad.
    reply = {"cfsList": boxes, "cfsName": "MF003", "autoRefill": 1 if any(g.get("endless") for g in gates) else 0,
             "rackFilament": {"cId": "T0A", "filamentType": "", "filamentsColor": "", "attach": False,
                              "filamentProgress": 0, "state": 0, "rfidState": 0, "selected": False, "editStatus": 0}}
    groups = endless_groups_for_app(gates)
    if groups:
        reply["same_material"] = groups
    return reply

def build_slot_info(gates, slot):
    """Reply to {"cId": "T1A"}: the details Creality Print shows for one slot."""
    gate = slot_to_gate(slot)
    g = next((x for x in gates if x["gate"] == gate), None)
    if not g or not g.get("known", g["loaded"]):
        return {"cId": slot, "filamentType": "", "filamentsColor": "", "name": ""}
    temp = g.get("temp") or 0
    return {"cId": slot, "name": g["name"] or g["material"], "filamentType": g["material"],
            "filamentsColor": "#FF" + (g["color"] or "FFFFFF"), "cBrandName": g["vendor"] or "Generic",
            "nozzleTempMin": max(0, temp - 20) if temp else 190, "nozzleTempMax": temp + 20 if temp else 230,
            "cPressureAdvance": 0}

def build_boxs_info(gates):
    """Same gates in the K2's boxsInfo layout (the app reads this saved property). Box type 0 is a
    CFS, type 1 the external spool holder; colours are "#0rrggbb"."""
    boxes = []
    for b in range((len(gates) + 3) // 4):
        mats = []
        for g in gates[b * 4:b * 4 + 4]:
            on, shown = g["loaded"], g.get("known", g["loaded"])
            temp = g.get("temp") or 0
            mats.append({"id": g["gate"] % 4, "vendor": g["vendor"] or "Generic", "type": g["material"] if shown else "",
                         "color": "#0" + (g["color"] or "FFFFFF").lower() if shown else "", "name": g["name"] or g["material"],
                         "rfid": "", "percent": 100 if on else 0, "state": 1 if on else 0,
                         "selected": 1 if g.get("selected") else 0, "editStatus": 0, "pressure": 0.04,
                         "minTemp": max(0, temp - 20) if temp else 190, "maxTemp": temp + 20 if temp else 230})
        boxes.append({"id": b + 1, "state": 1, "type": 0, "humidity": 0, "temp": 0, "materials": mats})
    return {"materialBoxs": boxes}

# --- CFS buttons in the app (slot edit, load/unload, auto refill) -> Happy Hare ---
SPOOL_HOLDER_SLOTS = ("R1A", "T0A")      # the external spool holder, depending on the printer profile
SLOT_EDIT_FIELDS = ("filamentType", "filamentsColor", "name", "cBrandName", "nozzleTempMin", "nozzleTempMax")
FEED_LOCK = threading.Lock()              # one load/unload at a time
_KLIPPER_OBJECTS = {"t": 0, "names": set()}

def endless_groups_for_app(gates):
    """Happy Hare EndlessSpool groups with 2 or more gates, in the app's same_material layout:
    [material, colour, [slots], material]."""
    groups = {}
    for g in gates:
        groups.setdefault(g.get("group", g["gate"]), []).append(g)
    out = []
    for members in groups.values():
        if len(members) < 2:
            continue
        first = next((m for m in members if m["loaded"]), None) or next((m for m in members if m.get("known")), members[0])
        out.append([first["material"], "#FF" + (first["color"] or "FFFFFF"),
                    [gate_to_slot(m["gate"]) for m in members], first["material"]])
    return out

def endless_groups_from_app(groups, num_gates):
    """The app's same_material groups -> one EndlessSpool group number per gate (Happy Hare GROUPS=).
    Gates not in any group get a group of their own."""
    out = list(range(num_gates))
    for grp in groups if isinstance(groups, list) else []:
        slots = grp[2] if isinstance(grp, list) and len(grp) > 2 and isinstance(grp[2], list) else []
        gates = sorted({g for g in (slot_to_gate(s) for s in slots) if g is not None and 0 <= g < num_gates})
        if len(gates) >= 2:
            for g in gates:
                out[g] = gates[0]
    return out

def app_color(value):
    """App colour ("#3366FF", "#FF3366FF" with alpha first, or "#03366ff") -> 'rrggbb', or ''."""
    v = str(value or "").strip().lstrip("#")
    return v[-6:].lower() if re.fullmatch(r"[0-9a-fA-F]{6,8}", v) else ""

def safe_text(value, limit=40):
    """Filament name or brand, cut down to characters that are safe inside a quoted G-code value."""
    return re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9 ._()+\-]", "", str(value or ""))).strip()[:limit]

def gate_map_command(params, num_gates):
    """The app's slot edit -> MMU_GATE_MAP for that gate, or None if there is nothing usable in it."""
    gate = slot_to_gate(params.get("cId"))
    if gate is None or not 0 <= gate < num_gates:
        return None
    parts = [f"MMU_GATE_MAP GATE={gate}"]
    material = re.sub(r"[^A-Za-z0-9+_\-]", "", str(params.get("filamentType") or ""))[:20]
    if material:
        parts.append(f"MATERIAL={material.upper()}")
    color = app_color(params.get("filamentsColor"))
    if color:
        parts.append(f"COLOR={color}")
    for field, word in (("name", "NAME"), ("cBrandName", "VENDOR")):
        text = safe_text(params.get(field))
        if text:
            parts.append(f'{word}="{text}"')
    temps = [t for t in (as_temp(params.get("nozzleTempMin")), as_temp(params.get("nozzleTempMax")))
             if t is not None and 150 <= t <= 350]
    if temps:
        parts.append(f"TEMP={int(round(sum(temps) / len(temps)))}")
    return " ".join(parts) if len(parts) > 1 else None

def gcode_error(res):
    """None if Moonraker ran the G-code, else what went wrong in plain words."""
    if res is None:
        return "no answer from Moonraker"
    if res.status_code == 200:
        return None
    try:
        return str(res.json()["error"]["message"]).strip()
    except Exception:
        return f"Moonraker said HTTP {res.status_code}"

def klipper_has(name):
    """True if Klipper has this object, e.g. 'gcode_macro JKS_LOAD'. Re-checked every 10 minutes."""
    now = time.time()
    if now - _KLIPPER_OBJECTS["t"] > 600:
        try:
            r = requests.get(f"{MOONRAKER}/printer/objects/list", timeout=3)
            _KLIPPER_OBJECTS.update(t=now, names=set(r.json()["result"]["objects"]))
        except Exception:
            pass
    return name in _KLIPPER_OBJECTS["names"]

def feed_check():
    """(reason not to, Happy Hare status) before a load/unload. The reason is None when it is safe."""
    if START_JOB is not None:
        return "a print is being started", {}
    try:
        r = requests.get(f"{MOONRAKER}/printer/objects/query?print_stats=state&mmu=action,gate,filament,num_gates", timeout=3)
        status = r.json()["result"]["status"]
    except Exception:
        return "I couldn't check whether the printer is printing", {}
    state = (status.get("print_stats") or {}).get("state")
    mmu = status.get("mmu") or {}
    if state in ("printing", "paused"):
        return f"a print is {state}", mmu
    action = str(mmu.get("action") or "Idle")
    if mmu and action.lower() != "idle":
        return f"the MMU is busy ({action})", mmu
    return None, mmu

def feed_script(load, gate, temp, mmu, jks):
    """G-code lines for the app's load/unload button, or (None, reason). gate None = the spool holder.
    Uses JKS_LOAD / JKS_UNLOAD when JKS is installed, otherwise Happy Hare's own commands."""
    num_gates = int(mmu.get("num_gates") or 0)
    filament = str(mmu.get("filament") or "").lower()   # Happy Hare: "Loaded", "Unloaded" or partly loaded
    current = mmu.get("gate")
    t = f" TEMP={temp}" if temp else ""
    unload = "JKS_UNLOAD" + t if jks else "MMU_UNLOAD"
    if gate is None:
        if num_gates:
            return None, "the spool holder isn't one of the MMU's gates, so load it by hand"
        if not jks:
            return None, "there is no JKS_LOAD / JKS_UNLOAD macro to do it with"
        return [("JKS_LOAD" + t) if load else unload], None
    if not num_gates:
        return None, "this printer has no Happy Hare MMU"
    if not 0 <= gate < num_gates:
        return None, f"the MMU only has {num_gates} gates"
    slot = gate_to_slot(gate)
    if load:
        if filament == "loaded" and current == gate:
            return None, f"{slot} (gate {gate}) is already loaded"
        lines = [unload] if filament != "unloaded" else []   # Happy Hare won't change gate while loaded
        lines += [f"JKS_LOAD GATE={gate}{t}"] if jks else [f"MMU_SELECT GATE={gate}", "MMU_LOAD"]
    else:
        if filament == "unloaded":
            return None, "nothing is loaded in the toolhead"
        if filament == "loaded" and current != gate:
            return None, f"{slot} (gate {gate}) isn't the filament in the toolhead (gate {current} is)"
        lines = [unload]
    if temp and not jks:                                     # JKS heats and cools by itself
        lines = [f"M109 S{temp}"] + lines + ["M104 S0"]
    return lines, None

def start_feed(slot, feed, temp_value):
    """The app's Load / Unload button. Refuses while printing; runs in the background. True if started."""
    if str(feed).strip() not in ("0", "1"):
        log(f"[-] Ignoring a load/unload request with feed={feed!r}.")
        return False
    load = str(feed).strip() == "1"
    what = f"{'load' if load else 'unload'} {slot or 'the spool holder'}"
    gate = None
    if slot and slot not in SPOOL_HOLDER_SLOTS:
        gate = slot_to_gate(slot)
        if gate is None or gate < 0:
            log(f"[-] Not going to {what}: that isn't a slot I know.")
            return False
    temp = as_temp(temp_value)
    temp = int(temp) if temp and 150 <= temp <= 320 else None   # 0 or missing: let Happy Hare / JKS decide
    if not FEED_LOCK.acquire(blocking=False):
        log(f"[!] Not going to {what}: another load/unload from the app is still running.")
        return False
    try:
        why, mmu = feed_check()
        script = None
        if not why:
            script, why = feed_script(load, gate, temp, mmu, klipper_has("gcode_macro JKS_LOAD"))
    except Exception as e:
        why = f"something went wrong checking the printer ({e})"
    if why:
        FEED_LOCK.release()
        log(f"[!] Not going to {what}: {why}.")
        return False

    def run():
        try:
            log(f"[*] Creality Cloud asked to {what}: {' / '.join(script)}")
            err = gcode_error(moonraker_post("/printer/gcode/script", {"script": "\n".join(script)}, timeout=900))
            log(f"[+] Finished: {what}." if not err else f"[-] Couldn't {what}: {err}")
        finally:
            _CFS_PRESENCE["t"] = 0      # show the new state in the app straight away
            FEED_LOCK.release()
    threading.Thread(target=run, daemon=True).start()
    return True

def handle_cfs_set(params):
    """A "set" from the app's CFS screen: load/unload, re-read RFID, or edit a slot's filament."""
    slot = str(params.get("cId") or "").strip().upper()
    reply = {"cId": slot} if slot else {}
    if CFS_MODE == "off":
        log("[*] Ignoring a CFS button from the app: cfs_mode is off in config.json.")
        return reply
    if "feed" in params:
        reply["feed"] = params.get("feed")
        if not start_feed(slot, params.get("feed"), params.get("feedStateTemp2")):
            reply["error"] = "refused"
        return reply
    if "cRFIDRefresh" in params:
        # Happy Hare has no RFID reader to ask, and a gate check moves filament, so just read the gates again.
        log(f"[*] Re-read RFID for {slot}: nothing to scan on a Happy Hare MMU, so the slot list is just refreshed.")
        _CFS_PRESENCE["t"] = 0
        reply["cRFIDRefresh"] = params.get("cRFIDRefresh")
        return reply
    if not any(k in params for k in SLOT_EDIT_FIELDS):
        return reply
    if slot in SPOOL_HOLDER_SLOTS:
        log("[-] Not saving the spool holder's filament: it isn't one of the MMU's gates.")
        return reply
    gates = get_mmu_gates()
    cmd = gate_map_command(params, len(gates))
    if not gates or not cmd:
        log(f"[-] Not saving the filament for {slot}: " +
            ("there is no Happy Hare MMU." if not gates else "that slot isn't one of the MMU's gates, or nothing in the edit could be used."))
        return reply
    err = gcode_error(send_gcode(cmd))
    log(f"[+] Saved the filament for {slot}: {cmd}" if not err else f"[-] Happy Hare didn't save the filament for {slot}: {err}")
    _CFS_PRESENCE["t"] = 0
    return reply

def set_auto_refill(on=None, groups=None):
    """The app's auto refill switch / same-material groups -> Happy Hare EndlessSpool."""
    gates = get_mmu_gates()
    if not gates:
        log("[*] Auto refill changed in the app, but there is no Happy Hare MMU to pass it to.")
        return False
    cmd = "MMU_ENDLESS_SPOOL QUIET=1"
    if on is not None:
        cmd += f" ENABLE={1 if on else 0}"
    if groups is not None:
        cmd += " GROUPS=" + ",".join(str(g) for g in endless_groups_from_app(groups, len(gates)))
    err = gcode_error(send_gcode(cmd))
    log(f"[+] EndlessSpool updated: {cmd}" if not err else f"[-] Happy Hare didn't change EndlessSpool: {err}")
    _CFS_PRESENCE["t"] = 0
    return not err

def gcode_tool_usage(gcode_path):
    """(number of filaments in the slice, indexes of the ones actually used)."""
    try:
        size = os.path.getsize(gcode_path)
        with open(gcode_path, "rb") as f:
            f.seek(max(0, size - 400_000))
            tail = f.read().decode("utf-8", errors="ignore")
    except Exception:
        return 0, []
    types = re.search(r"^; filament_type = (.+)$", tail, re.M)
    total = len([t for t in re.split(r"[;,]", types.group(1)) if t.strip()]) if types else 0
    used_m = re.search(r"^; filament used \[g\] = (.+)$", tail, re.M) or re.search(r"^; filament used \[mm\] = (.+)$", tail, re.M)
    used = [i for i, v in enumerate(re.findall(r"[0-9.]+", used_m.group(1))) if float(v) > 0] if used_m else []
    return total, used

_GCODES_ROOT = {"path": None}

def gcodes_root():
    if not _GCODES_ROOT["path"]:
        try:
            roots = requests.get(f"{MOONRAKER}/server/files/roots", timeout=3).json().get("result") or []
            _GCODES_ROOT["path"] = next((r.get("path") for r in roots if r.get("name") == "gcodes"), None)
        except Exception:
            return None
    return _GCODES_ROOT["path"]

def local_rel_path(target):
    """'/local/a.gcode', 'printbox:/local/a.gcode' (newer website) -> 'a.gcode'."""
    t = re.sub(r"^[a-zA-Z]+:(?=/)", "", str(target or ""))
    return re.sub(r"^/(local|usb)/?", "", t).lstrip("/")

def local_gcode_path(target):
    """Absolute path of a printer file inside the gcodes folder, or None."""
    root = gcodes_root()
    if not root:
        return None
    path = os.path.realpath(os.path.join(root, local_rel_path(target)))
    return path if path.startswith(os.path.realpath(root) + os.sep) and os.path.isfile(path) else None

def parse_gcode_for_app(target):
    """Reply to the app's queryParseGCode (sent before printing a file): state 2 = done, with the
    slicer's filaments so the app can map them to CFS slots. state 3 = couldn't read it."""
    t = str(target or "")
    reply = {"state": 2, "url": t, "progress": 100, "filamentsList": [], "filamentColorUsedList": []}
    if t.startswith("http"):
        return reply                      # cloud file: nothing to read locally, let the app go on
    root = gcodes_root()
    rel = local_rel_path(t)
    path = os.path.realpath(os.path.join(root or "", rel))
    if not root or not path.startswith(os.path.realpath(root) + os.sep) or not os.path.isfile(path):
        reply["state"] = 3
        return reply
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - 400_000))
            tail = f.read().decode("utf-8", errors="ignore")
    except Exception:
        reply["state"] = 3
        return reply
    def field(name):
        m = re.search(rf"^; {name} = (.+)$", tail, re.M)
        return [x.strip() for x in re.split(r"[;,]", m.group(1))] if m else []
    types, colours, dias = field("filament_type"), field("filament_colour"), field("filament_diameter")
    grams = [float(x) for x in re.findall(r"[0-9.]+", ";".join(field(r"filament used \[g\]")))]
    total, used = gcode_tool_usage(path)
    idx = used or list(range(len(types)))
    for i in idx:
        col = colours[i] if i < len(colours) else "#FFFFFF"
        reply["filamentsList"].append({
            "filamentId": str(i + 1), "filamentType": types[i] if i < len(types) else "PLA",
            "filamentsColor": col, "filamentColor": col,
            "filamentDiameter": float(dias[i]) if i < len(dias) and dias[i] else 1.75})
        reply["filamentColorUsedList"].append(grams[i] if i < len(grams) else 0)
    return reply

def cfs_entry_tools(entries):
    """G-code tools named by filamentId (T1A = T0, T1B = T1, ...), or None if it doesn't name them.
    Creality Print 7.2 sends the tool in filamentId and the CFS slot in cId. Older Uploader versions send
    the slot in both, so filamentId only counts as the tool when it differs from cId in some entry."""
    tools = [slot_to_gate(e.get("filamentId")) for e in entries]
    if any(t is None or t < 0 for t in tools) or len(set(tools)) != len(tools):
        return None
    slots = [slot_to_gate(e.get("cId")) for e in entries]
    return tools if any(s is not None and s != t for s, t in zip(slots, tools)) else None

def apply_cfs_mapping(filaments_list, gcode_path):
    """Point each G-code tool at the MMU gate the cloud mapped it to (Happy Hare tool-to-gate map).
    The cloud sends one entry per filament the slicer used, in slicer order. cId is the slot to print from."""
    entries = [e for e in (filaments_list or []) if isinstance(e, dict)]
    if not entries:
        return
    total, used = gcode_tool_usage(gcode_path)
    named = cfs_entry_tools(entries)
    if named:
        tools = named
    elif total and len(entries) == total:
        tools = list(range(total))
    elif used and len(entries) == len(used):
        tools = used
    else:
        tools = list(range(len(entries)))
    for tool, e in zip(tools, entries):
        gate = slot_to_gate(e.get("cId"))
        if gate is None:
            gate = slot_to_gate(e.get("filamentId"))
        if gate is None:
            log(f"[-] CFS mapping: no slot for tool {tool}: {e!r}")
            continue
        log(f"[+] CFS mapping: T{tool} -> gate {gate} ({gate_to_slot(gate)}, {e.get('filamentType', '')} {e.get('filamentsColor', '')})")
        send_gcode(f"MMU_TTG_MAP TOOL={tool} GATE={gate} QUIET=1")

def get_klipper_pos():
    try:
        res = requests.get(f"{MOONRAKER}/printer/objects/query?toolhead", timeout=2)
        pos = res.json()["result"]["status"]["toolhead"]["position"]
        return f"X:{pos[0]:.2f} Y:{pos[1]:.2f} Z:{pos[2]:.2f}"
    except Exception:
        return "X:0.00 Y:0.00 Z:0.00"

def get_exclude_objects():
    try:
        res = requests.get(f"{MOONRAKER}/printer/objects/query?exclude_object", timeout=2)
        if res.status_code == 200:
            eo = res.json()["result"]["status"].get("exclude_object", {})
            objs = eo.get("objects", [])
            excluded = eo.get("excluded_objects", [])
            return [{"id": i, "name": o.get("name", ""), "excluded": o.get("name", "") in excluded}
                    for i, o in enumerate(objs)]
    except Exception:
        pass
    return []

def sanitize_filename(p):
    if not p:
        return ""
    p = p.lstrip("/")
    return p[len("gcodes/"):] if p.startswith("gcodes/") else p

def get_clean_moonraker_files():
    try:
        res = requests.get(f"{MOONRAKER}/server/files/list?root=gcodes", timeout=5)
        if res.status_code == 200:
            files = res.json()["result"]
            files.sort(key=lambda x: x.get("modified", 0), reverse=True)
            return files
    except Exception:
        pass
    return []

def get_paged_files(page_idx, origin=0):
    clean_files = get_clean_moonraker_files()
    pages = [clean_files[i:i + 5] for i in range(0, len(clean_files), 5)]
    if not pages:
        return {"tf": origin, "fileinfo": "", "pageindex": 0}
    if page_idx < len(pages):
        selected = pages[page_idx]
        prefix = "/usb:" if origin == 1 else "/local:"
        fileinfo_str = ""
        for f in selected:
            safe_name = sanitize_filename(f.get("path", ""))
            fsize = int(f.get("size", 0))
            fdate = int(f.get("modified", 0))
            fileinfo_str += f"{prefix}{safe_name}:{fsize}:{fdate};"
        return {"tf": origin, "fileinfo": fileinfo_str, "pageindex": page_idx}
    return {"tf": origin, "fileinfo": "", "pageindex": page_idx}

def get_app_file_rows(page_idx, origin=0):
    """reqGcodeFile's newer answer (retGcodeFileInfo2): the same page as get_paged_files, as rows with pictures."""
    clean_files = get_clean_moonraker_files()
    page = clean_files[page_idx * 5:page_idx * 5 + 5] if page_idx >= 0 else []
    path_prefix = "/usb" if origin == 1 else "/local"
    rows = []
    for f in page:
        safe_name = sanitize_filename(f.get("path", ""))
        fsize, fdate = int(f.get("size", 0)), int(f.get("modified", 0))
        local_pic, thumb = file_pictures(f.get("path", ""), f.get("modified", 0), f.get("size", 0))
        row = {"name": safe_name, "path": f"{path_prefix}/{safe_name}", "file_size": fsize,
               "file_create_time": fdate, "create_time": fdate, "custom_types": 1,
               # Creality's printers write this one as "humbnail/<picture name>" (sic).
               "thumbnail": ("humbnail/" + local_pic) if local_pic else "", "preview": local_pic}
        if thumb:
            row["cxy_thumbnail"] = thumb
        rows.append(row)
    return rows

def get_web_file_array(page_num_1based, origin=0):
    clean_files = get_clean_moonraker_files()
    page_size = 10
    pages = [clean_files[i:i + page_size] for i in range(0, len(clean_files), page_size)]
    idx = max(0, int(page_num_1based) - 1)
    if idx >= len(pages):
        return []
    path_prefix = "/usb" if origin == 1 else "/local"
    result = []
    for f in pages[idx]:
        safe_name = sanitize_filename(f.get("path", ""))
        fsize = int(f.get("size", 0))
        fdate = int(f.get("modified", 0))
        # Pictures, laid out like Creality's own printers: cxy_thumbnail is the Creality Cloud link (the website
        # uses it), thumbnail/preview the printer-side picture name (the app and new workbench fetch that from
        # the printer: see the picture server below). "" until the picture has been checked in the background.
        local_pic, thumb = file_pictures(f.get("path", ""), f.get("modified", 0), f.get("size", 0))
        row = {
            # The app sends "path" back verbatim as opGcodeFile when you press print,
            # so it must be the full path, not just the folder.
            "address": "", "path": f"{path_prefix}/{safe_name}", "name": safe_name, "fileName": safe_name,
            "size": fsize, "file_size": fsize, "time": fdate, "file_create_time": fdate, "create_time": fdate,
            "custom_types": 1, "thumbnail": local_pic, "preview": local_pic, "isSelect": False
        }
        if thumb:
            row["cxy_thumbnail"] = thumb
        result.append(row)
    return result

# --- PRINT PREVIEWS (thumbnails) ---
# The Creality app can only show pictures hosted by Creality Cloud. For each G-code file the bridge takes the
# largest PNG thumbnail Moonraker found in it, asks the cloud where to put it (localPrint), uploads it, and then
# sends the picture's link with the file list and the print status. Everything runs in one background thread,
# so a slow or failed upload never holds up a print or a reply. Pictures are remembered by MD5 in
# thumb_cache.json, so the same picture is never uploaded twice.
# Tested 22 Dec 2026 on Larry (Ender-3 S1 Pro): the pictures show in Creality Cloud's website (device page,
# Local File tab), but not in the phone app's file manager. "cloud_previews": false turns uploads off.
CLOUD_PREVIEWS = bool(CONFIG.get("cloud_previews", True))
# The phone app and the new web workbench don't use the cloud link: like with Creality's own printers, they fetch
# http://<printer>/downloads/thumbnail/<picture name> from the printer itself. The bridge answers those on
# 127.0.0.1:<thumbnail_port>, and nginx (Mainsail/Fluidd own port 80) passes /downloads/ on to it:
# see bridge-thumbs-nginx.sh. 0 = off.
THUMB_PORT = int(CONFIG.get("thumbnail_port", 7128) or 0)
STOCK_PICTURE_DIR = "/mnt/UDISK/creality/local_gcode/original"  # the picture name Creality's printers use
THUMB_CACHE_PATH = os.path.join(BASE_DIR, "thumb_cache.json")
THUMB_API = "https://api.crealitycloud.com/api/cxy/v2/device/user/localPrint"
THUMB_MAX_BYTES = 2 * MB
THUMB_CACHE_MAX = 300          # pictures (and files) remembered; the oldest are forgotten first
THUMB_RETRY_SECONDS = 600      # a file whose upload failed is tried again after this long
THUMB_PAUSE_SECONDS = 1800     # after the cloud refuses the sign-in key, no uploads for this long
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
THUMB_LOCK = threading.Lock()
THUMBS = {"files": {}, "urls": {}}   # files: {path: {modified, size, md5}}, urls: {md5: link}
THUMB_STATE = {"loaded": False, "queue": None, "queued": set(), "failed": {}, "paused_until": 0, "said": set()}

class ThumbnailError(Exception):
    pass

class ThumbnailsPaused(ThumbnailError):
    pass  # already explained once in the log

def thumb_say_once(key, msg):
    """Log a problem the first time only, so a missing sign-in doesn't fill the log."""
    if key not in THUMB_STATE["said"]:
        THUMB_STATE["said"].add(key)
        log(msg)

def load_thumb_cache():
    with THUMB_LOCK:
        if THUMB_STATE["loaded"]:
            return
        THUMB_STATE["loaded"] = True
        try:
            with open(THUMB_CACHE_PATH, "r") as tf:
                saved = json.load(tf)
            for part in ("files", "urls"):
                if isinstance(saved.get(part), dict):
                    THUMBS[part] = saved[part]
        except FileNotFoundError:
            pass
        except Exception as e:
            log(f"[-] Print previews: could not read {os.path.basename(THUMB_CACHE_PATH)} ({e}); starting afresh.")

def save_thumb_cache():
    with THUMB_LOCK:
        for part in ("files", "urls"):
            while len(THUMBS[part]) > THUMB_CACHE_MAX:
                THUMBS[part].pop(next(iter(THUMBS[part])))
        data = json.dumps(THUMBS)
    try:
        tmp = THUMB_CACHE_PATH + ".tmp"
        with open(tmp, "w") as tf:
            tf.write(data)
        os.replace(tmp, THUMB_CACHE_PATH)
    except Exception as e:
        log(f"[-] Print previews: could not save {os.path.basename(THUMB_CACHE_PATH)} ({e}).")

def thumbs_wanted():
    return CLOUD_PREVIEWS or THUMB_PORT > 0

def known_picture(path, modified=None, size=None):
    """What is known about this file's picture: {"md5": "" when it has none, "url": cloud link or ""}, or None
    while it is still being checked. Never waits: an unknown or changed file is queued for the background thread."""
    path = sanitize_filename(path)
    if not path or not thumbs_wanted():
        return None
    load_thumb_cache()
    with THUMB_LOCK:
        known = THUMBS["files"].get(path)
        url = THUMBS["urls"].get(known.get("md5", "")) if known else None
    changed = known is None or (modified is not None and known.get("modified") != modified) or \
        (size is not None and known.get("size") != size)
    if changed or (CLOUD_PREVIEWS and known.get("md5") and not url):
        queue_thumbnail(path)
    if changed:
        return None
    return {"md5": known.get("md5", ""), "url": (url or "") if CLOUD_PREVIEWS else ""}

def cloud_thumbnail(path, modified=None, size=None):
    """Creality Cloud link for this G-code file's picture, or "" if there isn't one (yet)."""
    known = known_picture(path, modified, size)
    return known["url"] if known else ""

def file_pictures(path, modified=None, size=None):
    """(printer-side picture name, Creality Cloud link) for a file-list row; each "" when there is none (yet)."""
    known = known_picture(path, modified, size)
    if not known or not known["md5"] or not (THUMB_PORT or known["url"]):
        return "", known["url"] if known else ""
    # The whole file path, folders and .gcode ending included, so the picture server finds the file again.
    return f"{STOCK_PICTURE_DIR}/{sanitize_filename(path)}.png", known["url"]

def print_thumbnail(filename):
    """Picture link for the file being printed. Each new print checks the file again, in case it was
    re-sliced under the same name (an unchanged picture is matched by MD5, not uploaded again)."""
    path = sanitize_filename(filename)
    if not path or not thumbs_wanted():
        return ""
    if THUMB_STATE.get("printing") != path:
        THUMB_STATE["printing"] = path
        load_thumb_cache()
        queue_thumbnail(path)
    return cloud_thumbnail(path)

def thumb_due(path):
    """False while a recent failure for this file is still waiting out THUMB_RETRY_SECONDS."""
    return time.time() - THUMB_STATE["failed"].get(path, 0) >= THUMB_RETRY_SECONDS

def queue_thumbnail(path):
    if not thumb_due(path):
        return
    with THUMB_LOCK:
        if path in THUMB_STATE["queued"]:
            return
        if THUMB_STATE["queue"] is None:
            import queue
            THUMB_STATE["queue"] = queue.Queue(maxsize=32)
            threading.Thread(target=thumbnail_worker, name="thumbnails", daemon=True).start()
        try:
            THUMB_STATE["queue"].put_nowait(path)
            THUMB_STATE["queued"].add(path)
        except Exception:
            pass  # queue full: it is asked for again next time the file is listed

def thumbnail_worker():
    while True:
        path = THUMB_STATE["queue"].get()
        try:
            make_thumbnail(path)
            THUMB_STATE["failed"].pop(path, None)
        except ThumbnailsPaused:
            THUMB_STATE["failed"][path] = time.time()
        except ThumbnailError as e:
            THUMB_STATE["failed"][path] = time.time()
            log(f"[-] Print preview for '{path}' not uploaded: {e}. The print is not affected.")
        except Exception as e:
            THUMB_STATE["failed"][path] = time.time()
            log(f"[-] Print preview for '{path}' not uploaded ({type(e).__name__}: {redact_url_in(e)}). The print is not affected.")
        finally:
            with THUMB_LOCK:
                THUMB_STATE["queued"].discard(path)

def pick_thumbnail(meta):
    """Moonraker file metadata -> the largest PNG thumbnail's relative_path, or None."""
    best = None
    for t in (meta or {}).get("thumbnails") or []:
        rel = str(t.get("relative_path") or "")
        if not rel.lower().endswith(".png"):
            continue
        area = int(t.get("width") or 0) * int(t.get("height") or 0)
        if best is None or area > best[0]:
            best = (area, rel)
    return best[1] if best else None

def read_picture(path):
    """(Moonraker metadata, PNG bytes of the file's largest picture, or None when it has none)."""
    res = requests.get(f"{MOONRAKER}/server/files/metadata", params={"filename": path}, timeout=5)
    if res.status_code != 200:
        raise ThumbnailError(f"Moonraker has no details for this file (HTTP {res.status_code})")
    meta = res.json().get("result") or {}
    rel = pick_thumbnail(meta)
    if not rel:
        return meta, None
    folder = os.path.dirname(path)
    png_path = f"{folder}/{rel}" if folder else rel
    img = requests.get(f"{MOONRAKER}/server/files/gcodes/{requests.utils.quote(png_path)}", timeout=5)
    if img.status_code != 200:
        raise ThumbnailError(f"Moonraker could not send the picture (HTTP {img.status_code})")
    png = img.content
    if len(png) > THUMB_MAX_BYTES:
        raise ThumbnailError(f"the picture is too big ({len(png) // 1024} KB)")
    if not png.startswith(PNG_SIGNATURE):
        raise ThumbnailError("the picture is not a PNG file")
    return meta, png

def make_thumbnail(path):
    """Read the file's picture from Moonraker, note it, and (with cloud_previews) make sure Creality Cloud has it."""
    meta, png = read_picture(path)
    entry = {"modified": meta.get("modified"), "size": meta.get("size"), "md5": ""}
    if png:
        entry["md5"] = hashlib.md5(png).hexdigest()
        with THUMB_LOCK:
            url = THUMBS["urls"].get(entry["md5"])
        if CLOUD_PREVIEWS and not url:
            url = upload_thumbnail(png, entry["md5"], os.path.basename(path))
            with THUMB_LOCK:
                THUMBS["urls"][entry["md5"]] = url
            log(f"[+] Print preview uploaded for '{path}'.")
    else:
        thumb_say_once("none:" + path, f"[*] '{path}' has no picture in it, so the app will show a blank preview. "
                                       "Turn on G-code thumbnails in your slicer to get one.")
    with THUMB_LOCK:
        THUMBS["files"].pop(path, None)
        THUMBS["files"][path] = entry
    save_thumb_cache()

def current_print_file():
    try:
        res = requests.get(f"{MOONRAKER}/printer/objects/query?print_stats", timeout=2)
        return res.json()["result"]["status"]["print_stats"].get("filename", "") or ""
    except Exception:
        return ""

def picture_request_to_file(raw_path):
    """URL path the app asks the printer for -> the G-code file (relative to the gcodes root) whose picture it
    wants, or None. Only names of files Moonraker lists are accepted, so nothing else can be read."""
    p = unquote(urlsplit(raw_path).path)
    if p == "/downloads/original/current_print_image.png":
        name = sanitize_filename(current_print_file())
        return name or None
    for prefix in ("/downloads/thumbnail/", "/downloads/humbnail/", "/humbnail/"):
        if p.startswith(prefix):
            p = p[len(prefix):]
            break
    else:
        return None
    if p.startswith("humbnail/"):
        p = p[len("humbnail/"):]
    p = "/" + p.lstrip("/")
    if not p.startswith(STOCK_PICTURE_DIR + "/") or not p.lower().endswith(".png"):
        return None
    name = p[len(STOCK_PICTURE_DIR) + 1:-4]
    if not name or "\\" in name or "\x00" in name or any(part in ("", ".", "..") for part in name.split("/")):
        return None
    files = [sanitize_filename(f.get("path", "")) for f in get_clean_moonraker_files()]
    if name in files:
        return name
    # Older picture names: the file name without its .gcode ending, and maybe without its folder.
    for f in files:
        if os.path.splitext(f)[0] == name or ("/" not in name and os.path.splitext(os.path.basename(f))[0] == name):
            return f
    return None

def picture_for_request(raw_path):
    """PNG bytes to answer the app with, or None (-> 404)."""
    name = picture_request_to_file(raw_path)
    if not name:
        return None
    try:
        return read_picture(name)[1]
    except ThumbnailError:
        return None

def start_thumbnail_server():
    """Serve the files' pictures to the app on 127.0.0.1:THUMB_PORT, read-only, in a background thread."""
    if THUMB_PORT <= 0:
        return None
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class PictureHandler(BaseHTTPRequestHandler):
        server_version = "CrealityBridge"

        def log_message(self, fmt, *args):
            pass  # one line per picture would flood the log

        def send_cors(self):
            # The app/workbench page is on crealitycloud.com and asks a printer on the home network.
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "*")

        def do_OPTIONS(self):
            self.send_response(204)
            self.send_cors()
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self, body=True):
            try:
                png = picture_for_request(self.path)
            except Exception as e:
                thumb_say_once("server:" + type(e).__name__,
                               f"[-] Picture server: could not read a picture ({type(e).__name__}).")
                png = None
            if png:
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Cache-Control", "max-age=300")
            else:
                png = b"Not found"
                self.send_response(404)
                self.send_header("Content-Type", "text/plain")
            self.send_cors()
            self.send_header("Content-Length", str(len(png)))
            self.end_headers()
            if body:
                self.wfile.write(png)

        def do_HEAD(self):
            self.do_GET(body=False)

    class PictureServer(ThreadingHTTPServer):
        allow_reuse_address = os.name != "nt"  # on Windows it would let two programs share the port

    try:
        server = PictureServer(("127.0.0.1", THUMB_PORT), PictureHandler)
    except OSError as e:
        log(f"[-] Picture server: port {THUMB_PORT} is not free ({e}). The app won't show file pictures; "
            f"set another \"thumbnail_port\" in config.json. Everything else works.")
        return None
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="pictures", daemon=True).start()
    log(f"[*] Picture server for the Creality app on 127.0.0.1:{THUMB_PORT}.")
    return server

def cloud_headers(token):
    req_id = "Raspberry" + str(int(time.time()) % 10000) + "10" + str(int(random.random() * 89999 + 10000))
    return {"Content-Type": "application/json", "__CXY_JWTOKEN_": token, "__CXY_OS_VER_": "v0.0.1",
            "_CXY_OS_LANG_": "1", "__CXY_PLATFORM_": "5", "__CXY_DUID_": "234",
            "__CXY_APP_ID_": "creality_model", "__CXY_REQUESTID_": req_id}

def oss_host_ok(host):
    """The upload site must be plain https on Creality's Aliyun storage, nothing else."""
    try:
        u = urlsplit(host)
        return (u.scheme == "https" and u.hostname and not u.username and u.port in (None, 443)
                and not u.query and not u.fragment and u.path in ("", "/")
                and (u.hostname.endswith(".aliyuncs.com") or site_in(u.hostname, KNOWN_DOWNLOAD_SITES)))
    except ValueError:
        return False

def upload_thumbnail(png, md5, file_name):
    """Upload one PNG to Creality Cloud and return its public link."""
    if time.time() < THUMB_STATE["paused_until"]:
        raise ThumbnailsPaused("the cloud refused the sign-in key a short while ago")
    token = ACTIVE_JWT_TOKEN or JWT_TOKEN
    if not token:
        raise ThumbnailError("this bridge has no Creality Cloud sign-in key (run creality_login.py)")
    # The cloud looks the printer up by internalName: a model it knows ("Ender-3 S1 Pro" works), never empty.
    # Each request needs a new localPrintId; reusing one is refused as a "repeated operation".
    body = {"printer": {"internalName": PRINTER_MODEL, "name": PRINTER_MODEL, "type": 1},
            "localPrintId": uuid.uuid4().hex[:24],
            "fileName": file_name, "thumbnailMd5": md5, "type": 1}
    res = requests.post(THUMB_API, data=json.dumps(body), headers=cloud_headers(token), timeout=15)
    try:
        reply = res.json()
    except ValueError:
        raise ThumbnailError(f"the cloud sent an unreadable answer (HTTP {res.status_code})")
    if res.status_code not in (200, 201) or reply.get("code") != 0:
        if reply.get("code") == 4 or "token" in str(reply.get("msg", "")).lower():
            THUMB_STATE["paused_until"] = time.time() + THUMB_PAUSE_SECONDS
            thumb_say_once("token", "[!] Print previews: Creality Cloud refused the saved sign-in key (it has probably "
                                    f"expired). To fix it, run: python3 {os.path.join(BASE_DIR, 'creality_login.py')} "
                                    f"--config {CONFIG_PATH}")
        raise ThumbnailError(f"the cloud said no (code={reply.get('code')} msg={reply.get('msg')!r})")
    policy = (reply.get("result") or {}).get("uploadPolicy") or {}
    pol = {str(k).lower(): v for k, v in policy.items()}
    host, key = str(pol.get("host") or ""), str(pol.get("key") or "")
    if not oss_host_ok(host):
        raise ThumbnailError(f"the cloud gave an unexpected upload site ({safe_url(host)})")
    if not key or key.startswith("/") or ".." in key.split("/") or "?" in key or "#" in key:
        raise ThumbnailError("the cloud gave an unexpected file name for the picture")
    fields = {"key": key, "OSSAccessKeyId": pol.get("ossaccesskeyid", ""), "policy": pol.get("policy", ""),
              "Signature": pol.get("signature", ""), "callback": pol.get("callback", "")}
    up = requests.post(host, data={k: str(v) for k, v in fields.items()}, timeout=15,
                       files={"file": ("preview.png", png, "image/png")})
    if not 200 <= up.status_code < 300:
        raise ThumbnailError(f"the picture store said no (HTTP {up.status_code})")
    return host.rstrip("/") + "/" + key

def import_cloud_device():
    """Refresh tb_token from the saved key. Returns False only if the cloud couldn't be reached."""
    global TB_TOKEN
    try:
        if not JWT_TOKEN:
            return True
        url = "https://api.crealitycloud.com/api/cxy/v2/device/user/importDevice"
        req_id = "Raspberry" + str(int(time.time()) % 10000) + "10" + str(int(random.random() * 89999 + 10000))
        headers = {
            "Content-Type": "application/json",
            "__CXY_JWTOKEN_": JWT_TOKEN,
            "__CXY_OS_VER_": "v0.0.1",
            "_CXY_OS_LANG_": "1",
            "__CXY_PLATFORM_": "5",
            "__CXY_DUID_": "234",
            "__CXY_APP_ID_": "creality_model",
            "__CXY_REQUESTID_": req_id
        }
        mac = uuid.UUID(int=uuid.getnode()).hex[-12:].upper()
        data = json.dumps({"mac": mac, "iotType": 1, "deviceName": PRINTER_MODEL})
        res = requests.post(url, data=data, headers=headers, timeout=5)
        res_json = res.json()
        log(f"[*] Cloud Import Response: HTTP {res.status_code}, code={res_json.get('code')} msg={res_json.get('msg')!r}")
        if res_json.get("code") == 0 and res_json.get("result"):
            new_tb = res_json["result"].get("tbToken")
            if new_tb:
                TB_TOKEN = new_tb
                log(f"[*] Acquired provisioned tbToken {mask(TB_TOKEN)}")
                try:
                    CONFIG["tb_token"] = new_tb
                    save_config()
                except Exception as se:
                    log(f"[-] Could not persist tbToken to config.json: {se}")
        elif res_json.get("code") != 0:
            log("[!] Cloud import was refused (the saved key is probably expired). The existing tb_token is still in use.")
            log(f"[!] If the printer shows offline, run: python3 {os.path.join(BASE_DIR, 'creality_login.py')} --config {CONFIG_PATH}")
        return True
    except requests.exceptions.RequestException as e:
        log(f"[-] Cloud import: cloud unreachable ({type(e).__name__}); will retry.")
        return False
    except Exception as e:
        log(f"[-] Cloud Import Exception: {e}")
        return True

class SendCancelled(Exception):
    pass


class DownloadError(Exception):
    """A cloud download that was refused or failed. The text is plain English and safe to log."""


def is_https_link(link):
    return str(link).strip().lower().startswith("https://")


def is_public_ip(address):
    """False for private, loopback, link-local and other addresses that aren't on the public internet."""
    try:
        ip = ipaddress.ip_address(str(address).split("%")[0])
    except ValueError:
        return False
    if ip.version == 6:
        # IPv6 forms that carry an IPv4 address inside: judge the address that is really reached.
        inner = ip.ipv4_mapped or ip.sixtofour
        if inner is None and ip in ipaddress.ip_network("64:ff9b::/96"):
            inner = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        if inner is not None:
            return is_public_ip(inner)
        if ip.is_site_local:
            return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


class PublicOnlyConnection(urllib3.connection.HTTPSConnection):
    """Checks the address actually connected to, before anything is sent. This catches a site whose
    DNS answer changes between check_download_link() and the connection."""

    def _new_conn(self):
        sock = super()._new_conn()
        try:
            address = sock.getpeername()[0]
        except OSError:
            sock.close()
            raise
        if not is_public_ip(address):
            sock.close()
            raise DownloadError(f"the download site '{self.host}' is a private or local network address")
        return sock


class PublicOnlyPool(urllib3.connectionpool.HTTPSConnectionPool):
    ConnectionCls = PublicOnlyConnection


class PublicOnlyAdapter(requests.adapters.HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"https": PublicOnlyPool}


def download_session():
    """A requests session that can only speak https, and only to public addresses."""
    s = requests.Session()
    s.trust_env = False  # a proxy would do the connecting, and the address checks would mean nothing
    s.adapters.clear()   # drops plain http
    s.mount("https://", PublicOnlyAdapter())
    # Ask for the file exactly as stored: its checksum is of those bytes.
    s.headers["Accept-Encoding"] = "identity"
    return s


def site_in(host, sites):
    """True if host is one of the sites, or a subdomain of one."""
    return any(host == s or host.endswith("." + s) for s in sites)


def check_download_link(session, url):
    """Raise DownloadError unless url is https, on a public address and (if set) an allowed site.
    Used for the first link and again for every redirect. Returns (cleaned-up url, host)."""
    if not is_https_link(url):
        raise DownloadError("the download link is not https")
    try:
        # Checked in the form requests will really use, so the two can't disagree about the host.
        url = session.prepare_request(requests.Request("GET", str(url).strip())).url
        parts = urlsplit(url)
        host, port = (parts.hostname or "").rstrip("."), parts.port or 443
    except (ValueError, requests.exceptions.RequestException):
        raise DownloadError("the download link is not a valid web address") from None
    if not host or "\\" in parts.netloc or "@" in parts.netloc:
        raise DownloadError("the download link is not a valid web address")
    if ALLOWED_DOWNLOAD_SITES and not site_in(host, ALLOWED_DOWNLOAD_SITES):
        raise DownloadError(f"the download site '{host}' is not in allowed_download_sites in config.json")
    try:
        found = {a[4][0] for a in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
    except (OSError, UnicodeError):
        found = set()
    if not found:
        raise DownloadError(f"couldn't find the download site '{host}' (check the printer's internet and DNS)")
    if not all(is_public_ip(a) for a in found):
        raise DownloadError(f"the download site '{host}' is a private or local network address")
    if not site_in(host, KNOWN_DOWNLOAD_SITES):
        log(f"[*] Download site '{host}' is not on the bridge's known list. Carrying on.")
    return url, host


def open_download(session, url):
    """GET the link, checking every redirect before following it. Returns (response, host)."""
    for _ in range(MAX_REDIRECTS + 1):
        url, host = check_download_link(session, url)
        r = session.get(url, stream=True, timeout=60, allow_redirects=False)
        target = session.get_redirect_target(r)
        if target is None:
            if r.status_code != 200:
                r.close()
                raise DownloadError(f"the download site '{host}' answered HTTP {r.status_code}")
            return r, host
        r.close()
        url = urljoin(url, target)
        log(f"[*] Download link redirects to: {safe_url(url)}")
    raise DownloadError("the download link redirects too many times")


# Finished downloads waiting to be copied to Moonraker: {temp file: size}. The copy needs the same space
# again, so other downloads leave it alone. An entry stops counting once its temp file is deleted.
SPACE_HELD = {}
SPACE_LOCK = threading.Lock()


def space_held():
    """Call with SPACE_LOCK held."""
    for p in [p for p in SPACE_HELD if not os.path.exists(p)]:
        del SPACE_HELD[p]
    return sum(SPACE_HELD.values())


def write_limited(chunks, path, limit, what, cancelled):
    """Write chunks to path, counting real bytes. Stops at limit, or before the disk gets full."""
    total = 0
    with open(path, "wb") as out:
        for chunk in chunks:
            if cancelled and cancelled():
                raise SendCancelled()
            total += len(chunk)
            if total > limit:
                raise DownloadError(f"the {what} is bigger than the {limit // MB} MB limit")
            with SPACE_LOCK:
                keep = MIN_FREE_BYTES + space_held()
            if shutil.disk_usage(BASE_DIR).free - len(chunk) < keep:
                raise DownloadError("there isn't enough free space on the printer's storage")
            out.write(chunk)
    return total


def hold_space_for_upload(path):
    """The file gets copied into Moonraker's G-code folder next: make sure it fits there."""
    size = os.path.getsize(path)
    free_mb = free_space_mb()
    free = free_mb * MB if free_mb is not None else shutil.disk_usage(BASE_DIR).free
    with SPACE_LOCK:
        if free - size < MIN_FREE_BYTES + space_held():
            raise DownloadError("there isn't enough free space on the printer's storage")
        SPACE_HELD[path] = size


CRC64_CHECK = 0x995DC9BBDF1939FA  # the published result for b"123456789"


def python_crc64():
    """CRC-64/XZ (the ECMA-182 polynomial, as Alibaba OSS uses) in plain Python. Slow: last resort."""
    table = []
    for n in range(256):
        for _ in range(8):
            n = (n >> 1) ^ (0xC96C5795D7870F42 if n & 1 else 0)
        table.append(n)

    def update(data, crc):
        crc ^= 0xFFFFFFFFFFFFFFFF
        for b in data:
            crc = table[(crc ^ b) & 0xFF] ^ (crc >> 8)
        return crc ^ 0xFFFFFFFFFFFFFFFF
    return update


def fast_crc64():
    """The same sum from liblzma (xz), which Raspberry Pi OS, Armbian and Debian all include. None if missing."""
    for name in ("liblzma.so.5", ctypes.util.find_library("lzma")):
        try:
            fn = ctypes.CDLL(name).lzma_crc64 if name else None
        except (OSError, AttributeError):
            continue
        if fn is None:
            continue
        fn.argtypes, fn.restype = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint64], ctypes.c_uint64

        def update(data, crc, fn=fn):
            return fn(data, len(data), crc)
        if update(b"123456789", 0) == CRC64_CHECK:
            return update
    return None


def check_crc64(path, expected, cancelled=None):
    """Compare a downloaded file with the x-oss-hash-crc64ecma header (a decimal number)."""
    expected = str(expected or "").strip()
    if not re.fullmatch(r"[0-9]{1,20}", expected):
        log("[*] The download site sent no usable checksum, so the file can't be checked. Carrying on.")
        return
    update = fast_crc64()
    if update is None:
        log("[*] liblzma was not found: checking the download the slow way. A big file can take minutes.")
        update = python_crc64()
    crc = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(MB), b""):
            if cancelled and cancelled():
                raise SendCancelled()
            crc = update(chunk, crc)
    if crc != int(expected):
        raise DownloadError("the downloaded file is damaged (its checksum doesn't match)")
    log("[+] Download checksum OK.")


def unzipped_chunks(path):
    with gzip.open(path, "rb") as src:
        while True:
            try:
                chunk = src.read(MB)
            except (EOFError, OSError, zlib.error):
                raise DownloadError("the downloaded zip is damaged or incomplete") from None
            if not chunk:
                return
            yield chunk


def is_gzip_file(path):
    with open(path, "rb") as f:
        return f.read(2) == b"\x1f\x8b"


def new_temp_file(tmp_files):
    fd, path = tempfile.mkstemp(prefix=TEMP_PREFIX, dir=BASE_DIR)
    os.close(fd)
    tmp_files.append(path)
    return path


def remove_old_temp_files():
    """At startup: delete downloads left behind by a power cut or a restart."""
    for name in os.listdir(BASE_DIR):
        if name.startswith(TEMP_PREFIX):
            try:
                os.remove(os.path.join(BASE_DIR, name))
            except OSError:
                pass


def fetch_to_file(url, path, cancelled=None):
    """Download url to path, byte for byte as the site sent it. Returns the reply's headers."""
    try:
        with download_session() as session:
            r, host = open_download(session, url)
            with r:
                encoding = r.headers.get("Content-Encoding", "").strip().lower()
                if encoding not in ("", "identity", "gzip", "x-gzip"):
                    raise DownloadError(f"the download site '{host}' sent the file in a form the bridge can't read")
                total = write_limited(r.raw.stream(256 * 1024, decode_content=False), path,
                                      MAX_DOWNLOAD_BYTES, "download", cancelled)
                # Never used as a limit, but fewer bytes than promised means the file was cut short.
                promised = r.headers.get("Content-Length", "")
                chunked = "chunked" in r.headers.get("Transfer-Encoding", "").lower()
                if not total or (promised.isdigit() and not chunked and total < int(promised)):
                    raise DownloadError("the download was empty or cut short")
                return r.headers
    except requests.exceptions.SSLError:
        raise DownloadError("couldn't make a secure connection to the download site") from None
    except (requests.exceptions.Timeout, urllib3.exceptions.TimeoutError):
        raise DownloadError("the download site took too long to answer") from None
    except urllib3.exceptions.ProtocolError:
        raise DownloadError("the connection dropped, so the download was cut short") from None
    except (requests.exceptions.RequestException, urllib3.exceptions.HTTPError) as e:
        raise DownloadError(f"the connection to the download site failed ({type(e).__name__})") from None


def download_cloud_gcode(url, tmp_files, on_progress=None, wanted_name="", cancelled=None):
    """Download a Creality Cloud G-code (gzipped or not) next to the bridge and pick its file name.
    Returns (gcode_path, file_name). Every temp file made is added to tmp_files for the caller to delete.
    Raises DownloadError if the link isn't safe, the file is too big or it arrived damaged.
    Streams to disk (not /tmp, which can be RAM-backed) so large prints fit on 1 GB boards."""
    log(f"[*] Downloading Cloud G-code: {safe_url(url)}")
    gcode_path = new_temp_file(tmp_files)
    headers = fetch_to_file(url, gcode_path, cancelled)
    if not wanted_name:
        # Cloud files carry their real name (what Creality Print/the plugin called it) here.
        cd = headers.get("Content-Disposition", "")
        m = re.search(r"filename\*=UTF-8''([^;]+)", cd, re.I) or re.search(r'filename="?([^";]+)"?', cd, re.I)
        if m:
            wanted_name = requests.utils.unquote(m.group(1).strip())
    check_crc64(gcode_path, headers.get("x-oss-hash-crc64ecma"), cancelled)
    if on_progress:
        on_progress(50)

    # Twice at most: a .gz file can also have been gzipped for the transfer.
    for _ in range(2):
        if not is_gzip_file(gcode_path):
            break
        zipped, gcode_path = gcode_path, new_temp_file(tmp_files)
        write_limited(unzipped_chunks(zipped), gcode_path, MAX_UNZIPPED_BYTES, "unzipped file", cancelled)
        os.remove(zipped)
        tmp_files.remove(zipped)
    hold_space_for_upload(gcode_path)

    real_name = os.path.basename(str(wanted_name or "")).strip().replace(" ", "_")
    if not real_name:
        with open(gcode_path, "rb") as f:
            text_data = f.read(32768).decode('utf-8', errors='ignore')

        match = re.search(r';\s*model_name\s*[:=]\s*([^\r\n]+)', text_data, re.IGNORECASE)
        if match:
            real_name = match.group(1).strip().replace(" ", "_")

        if not real_name:
            exc_match = re.search(r'EXCLUDE_OBJECT_DEFINE NAME=([^\s\.]+)', text_data, re.IGNORECASE)
            if exc_match:
                real_name = exc_match.group(1).strip()

        if not real_name:
            obj_match = re.search(r';\s*printing object\s+([^\r\n]+)', text_data, re.IGNORECASE)
            if obj_match:
                real_name = obj_match.group(1).split("id:")[0].replace(".stl", "").replace(".STL", "").strip().replace(" ", "_")

    if real_name.lower().endswith(".gz"):
        real_name = real_name[:-3]
    if real_name and not real_name.lower().endswith(".gcode"):
        real_name += ".gcode"

    if not real_name:
        base_name = safe_url(url).split("/")[-1].replace(".gz", "")
        real_name = "CC_" + base_name
        if not real_name.endswith(".gcode"):
            real_name += ".gcode"

    # The name comes from the file or the sender: keep it a plain filename.
    real_name = re.sub(r"[^\w.\-]", "_", real_name).lstrip(".") or "CC_print.gcode"
    if on_progress:
        on_progress(100)
    return gcode_path, real_name


def free_space_mb():
    """Free space where Moonraker keeps G-codes, in MB (Creality Print checks it before a Send)."""
    try:
        r = requests.get(f"{MOONRAKER}/server/files/directory", params={"path": "gcodes", "extended": "false"}, timeout=5)
        r.raise_for_status()
        free = (r.json().get("result") or {}).get("disk_usage", {}).get("free")
        return round(float(free) / (1024 * 1024), 1) if free is not None else None
    except Exception:
        return None


def fan_gcode(template, pct):
    pct = max(0, min(100, int(round(float(pct)))))
    return template.replace("{pct}", str(pct)).replace("{speed}", f"{pct / 100:.2f}")


def printer_file_path(target):
    """A file the app names ('/local/a.gcode', 'printbox:/local/a.gcode' or its full path on the printer)
    as an absolute path inside the gcodes folder, or None. Nothing outside that folder, links included."""
    root = gcodes_root()
    if not root:
        return None
    t = re.sub(r"^[a-zA-Z]+:(?=/)", "", str(target or "")).strip()
    real_root = os.path.realpath(root)
    if os.path.isabs(t) and os.path.realpath(t).startswith(real_root + os.sep):
        path = os.path.realpath(t)
        return path if os.path.isfile(path) else None
    if t.startswith("/") and "/gcodes/" in t and not t.startswith(("/local", "/usb")):
        # The stock app names files by the K2's own path (/mnt/UDISK/printer_data/gcodes/...): same folder here.
        t = t.split("/gcodes/", 1)[1]
    return local_gcode_path(t)

def file_in_use(rel):
    """Why a printer file mustn't be moved or deleted right now (it is printing), or None."""
    try:
        st = requests.get(f"{MOONRAKER}/printer/objects/query?print_stats", timeout=3).json()
        ps = st["result"]["status"]["print_stats"]
    except Exception:
        return "I couldn't check what is printing"
    if ps.get("state") in ("printing", "paused") and ps.get("filename") == rel:
        return "it is printing right now"
    return None

def rename_printer_file(request):
    """Creality Print's rename (reNameGcode {"filePath": ..., "reName": "new.gcode"}). The file stays in its
    folder and keeps its type, never replaces another file, and the file being printed is left alone."""
    request = request if isinstance(request, dict) else {}
    target, new = request.get("filePath"), str(request.get("reName") or "").strip()
    path, root = printer_file_path(target), gcodes_root()
    if not path or not root:
        log(f"[-] Not renaming {target!r}: not a file in the printer's gcodes folder.")
        return False
    ext = os.path.splitext(path)[1]
    if new and not os.path.splitext(new)[1]:
        new += ext
    if (not new or len(new) > 200 or new.startswith(".") or re.search(r"[/\\:\x00-\x1f]", new)
            or os.path.splitext(new)[1].lower() != ext.lower()):
        log(f"[-] Not renaming {target!r} to {new!r}: the new name must be a plain file name ending in {ext}.")
        return False
    real_root = os.path.realpath(root)
    dest = os.path.join(os.path.dirname(path), new)
    rel = os.path.relpath(path, real_root).replace(os.sep, "/")
    rel_dest = os.path.relpath(dest, real_root).replace(os.sep, "/")
    if os.path.lexists(dest):
        log(f"[-] Not renaming '{rel}': there is already a file called '{rel_dest}'.")
        return False
    why = file_in_use(rel)
    if why:
        log(f"[-] Not renaming '{rel}': {why}.")
        return False
    try:
        r = requests.post(f"{MOONRAKER}/server/files/move",
                          json={"source": f"gcodes/{rel}", "dest": f"gcodes/{rel_dest}"}, timeout=10)
        r.raise_for_status()
        log(f"[+] Renamed '{rel}' to '{rel_dest}' (asked by Creality Cloud).")
        return True
    except Exception as e:
        log(f"[-] Rename failed for '{rel}': {e}")
        return False

def rename_box(value):
    """The other rename form, opGcodeFile "renamebox:/local:sub/old.gcode:new.gcode" (folder:file:new name)."""
    m = re.match(r"^renamebox:/(local|usb):(.+):([^:]+)$", str(value or ""), re.I)
    if not m:
        log(f"[-] Not renaming: I couldn't read {value!r}.")
        return False
    return rename_printer_file({"filePath": "/local/" + m.group(2).lstrip("/"), "reName": m.group(3)})

def delete_printer_file(target):
    """Creality Print's file delete (deleteLocalFiles): only files inside the gcodes folder, never the
    one being printed. Returns True when Moonraker deleted it."""
    path = printer_file_path(target)
    root = gcodes_root()
    if not path or not root:
        log(f"[-] Not deleting {target!r}: not a file in the printer's gcodes folder.")
        return False
    rel = os.path.relpath(path, os.path.realpath(root)).replace(os.sep, "/")
    why = file_in_use(rel)
    if why:
        log(f"[-] Not deleting '{rel}': {why}.")
        return False
    try:
        r = requests.delete(f"{MOONRAKER}/server/files/gcodes/{requests.utils.quote(rel)}", timeout=10)
        r.raise_for_status()
        log(f"[+] Deleted '{rel}' (asked by Creality Cloud).")
        return True
    except Exception as e:
        log(f"[-] Delete failed for '{rel}': {e}")
        return False


def total_print_time():
    """Lifetime print time in seconds, from Moonraker's job history."""
    try:
        r = requests.get(f"{MOONRAKER}/server/history/totals", timeout=5)
        r.raise_for_status()
        return int(float((r.json().get("result") or {}).get("job_totals", {}).get("total_print_time") or 0))
    except Exception:
        return None


TIMELAPSE = {"checked": 0, "available": False}


def timelapse_available():
    """True when Moonraker has the moonraker-timelapse component. Checked at most every 10 minutes."""
    if time.time() - TIMELAPSE["checked"] > 600:
        TIMELAPSE["checked"] = time.time()
        try:
            TIMELAPSE["available"] = requests.get(f"{MOONRAKER}/machine/timelapse/settings", timeout=3).status_code == 200
        except Exception:
            TIMELAPSE["available"] = False
    return TIMELAPSE["available"]


def set_timelapse(on):
    try:
        r = requests.post(f"{MOONRAKER}/machine/timelapse/settings",
                          params={"enabled": "true" if on else "false"}, timeout=5)
        r.raise_for_status()
        log(f"[*] Timelapse {'on' if on else 'off'} for the next print.")
        return True
    except Exception as e:
        log(f"[-] Timelapse setting failed: {e}")
        return False


def device_features():
    """What Creality Print may offer for this printer (it reads the "features" attribute)."""
    return ["printSettings.videoElapse"] if timelapse_available() else []


# Last values set from Creality Print / the app, echoed back in the attributes.
FAN_STATE = {"caseFanPct": 0, "auxiliaryFanPct": 0, "speedMode": 0, "videoElapse": 0}

# "Send" (not "Print") from Creality Print or the Cloud Uploader: {link without query: {state, progress}}.
# state 1 = working, 2 = done, 3 = failed, the same numbers queryParseGCode replies with.
SEND_JOBS = {}


def save_cloud_gcode(url, wanted_name=""):
    """Put a Creality Cloud G-code on the printer WITHOUT printing it: the same download as a cloud
    print, then upload to Moonraker with print=false. Safe while another print is running."""
    job = SEND_JOBS.setdefault(safe_url(url), {})
    job.update(state=1, progress=0, t=time.time())
    tmp_files = []
    body = None
    try:
        gcode_path, real_name = download_cloud_gcode(
            url, tmp_files, wanted_name=wanted_name, on_progress=lambda p: job.update(progress=min(p, 90)),
            cancelled=lambda: job.get("cancel"))
        if job.get("cancel"):
            raise SendCancelled()
        log(f"[+] Saving '{real_name}' to the printer (no print)...")
        body = StreamingMultipart("file", real_name, gcode_path, {"print": "false"})
        up = requests.post(f"{MOONRAKER}/server/files/upload", data=body,
                           headers={"Content-Type": body.content_type}, timeout=120)
        up.raise_for_status()
        job.update(state=2, progress=100, name=real_name)
        log(f"[+] Saved '{real_name}' to the printer.")
    except SendCancelled:
        job.update(state=3)
        log("[*] Send cancelled.")
    except DownloadError as e:
        job.update(state=3)
        log(f"[-] The file was not saved to the printer: {e}.")
    except Exception as e:
        job.update(state=3)
        log(f"[-] Save to printer failed: {redact_url_in(str(e))}")
    finally:
        # Forget jobs older than an hour so the table can't grow forever.
        for k in [k for k, v in SEND_JOBS.items() if time.time() - v.get("t", 0) > 3600]:
            SEND_JOBS.pop(k, None)
        if body is not None:
            body.close()
        for p in tmp_files:
            try:
                os.remove(p)
            except OSError:
                pass


def on_message(client, userdata, msg):
    global CURRENT_FAN_STATE, CURRENT_LED_STATE, ACTIVE_LIVESTREAM, ACTIVE_JWT_TOKEN
    global CURRENT_PRINT_ID, PRINT_START_TIME, CLOUD_PRINT_URL, IS_DOWNLOADING, DOWNLOAD_LOCK_TIME, LAST_ATTR_PAYLOAD
    try:
        payload = json.loads(msg.payload.decode("utf-8"))
        topic = msg.topic
        method = payload.get("method")
        params = payload.get("params", {})

        noisy_keys = {"pFileList", "uFileList", "printObjects"}
        if not (method == "get" and set(params.keys()).issubset(noisy_keys)):
            log(f"[<<< MQTT INCOMING <<<] Topic: {topic} | Payload: {json.dumps(redact(payload))}")

        if "v1/devices/me/rpc/request/" in topic:
            req_id = topic.split("/")[-1]
            rpc_reply = {}

            if method in ["set", "get"]:
                if "printId" in params and params["printId"]:
                    PREV_PRINT.update(id=CURRENT_PRINT_ID, start=PRINT_START_TIME, t=time.time())
                    CURRENT_PRINT_ID = str(params["printId"])
                    PRINT_START_TIME = int(time.time())
                    IS_DOWNLOADING = True
                    DOWNLOAD_LOCK_TIME = time.time()
                    save_state_cache()
                    log(f"[+] Captured Cloud printId: {CURRENT_PRINT_ID} (Start: {PRINT_START_TIME})")
                    
                    LAST_ATTR_PAYLOAD = "" 
                    client.publish("v1/devices/me/attributes", json.dumps({
                        "printId": CURRENT_PRINT_ID,
                        "printStartTime": str(PRINT_START_TIME)
                    }))
                    rpc_reply["printId"] = CURRENT_PRINT_ID

                slot_query = method == "get" and slot_to_gate(params.get("cId")) is not None
                if "cfsList" in params or "boxsInfo" in params or slot_query:
                    gates = get_mmu_gates()
                    if gates:
                        if "cfsList" in params:
                            cfs = build_cfs_list(gates)
                            rpc_reply.update(cfs)
                            rpc_reply["result"] = cfs
                        if "boxsInfo" in params:
                            rpc_reply["boxsInfo"] = build_boxs_info(gates)
                        if slot_query:
                            info = build_slot_info(gates, str(params.get("cId")).upper())
                            rpc_reply.update(info)
                            rpc_reply["result"] = info

                if "queryParseGCode" in params and safe_url(params.get("queryParseGCode")) in SEND_JOBS:
                    # Progress of a "Send" (download without printing), polled by Creality Print / the plugin.
                    job = SEND_JOBS[safe_url(params.get("queryParseGCode"))]
                    parsed = {"state": job.get("state", 1), "progress": job.get("progress", 0),
                              "url": str(params.get("queryParseGCode"))}
                    rpc_reply.update(parsed)
                    rpc_reply["result"] = parsed
                elif "queryParseGCode" in params:
                    parsed = parse_gcode_for_app(params.get("queryParseGCode"))
                    rpc_reply.update(parsed)
                    rpc_reply["result"] = parsed

                cfs_slot = str(params.get("cId") or "").strip().upper()
                if method == "set" and ("feed" in params or slot_to_gate(cfs_slot) is not None
                                        or cfs_slot in SPOOL_HOLDER_SLOTS):
                    rpc_reply.update(handle_cfs_set(params))

                for key, val in params.items():
                    if key not in noisy_keys:
                        log(f"[EXECUTE] {key} -> {mask(val) if key in SECRET_KEYS else repr(redact(val))}")

                    if key == "printId":
                        continue

                    elif key == "enableSelfTest" and str(val).strip() == "-1":
                        rpc_reply["enableSelfTest"] = -1   # -1 = leave the calibrate setting as it is

                    elif key == "enableSelfTest":
                        try:
                            on = int(val) == 1
                        except (TypeError, ValueError):
                            on = False
                        SELF_TEST.update(on=on, t=time.time())
                        if on and not SELF_TEST_GCODE:
                            log("[*] Calibrate was ticked, but self_test_gcode is not set in config.json.")
                        LAST_ATTR_PAYLOAD = ""
                        rpc_reply["enableSelfTest"] = 1 if on else 0

                    elif key == "printObjects":
                        objs = get_exclude_objects()
                        rpc_reply["printObjects"] = objs
                        rpc_reply["result"] = objs

                    elif key in ["excludeObjects", "excludeObject"]:
                        names = val if isinstance(val, list) else ([val] if isinstance(val, str) and val else [])
                        for obj_name in names:
                            obj_name = str(obj_name).strip()
                            if SAFE_OBJECT_NAME.fullmatch(obj_name):
                                send_gcode(f"EXCLUDE_OBJECT NAME={obj_name}")
                            else:
                                log(f"[-] Ignoring exclude request with unsafe object name: {obj_name!r}")
                        rpc_reply[key] = val

                    elif key == "pFileList":
                        f_arr = get_web_file_array(val, 0)
                        rpc_reply["pFileList"] = f_arr
                        rpc_reply["result"] = f_arr
                        # Creality's own printers also publish the page as an attribute, with page counts.
                        pages = {"page_size": len(f_arr), "total_page": max(1, -(-len(get_clean_moonraker_files()) // 10))}
                        rpc_reply.update(pages)
                        client.publish("v1/devices/me/attributes", json.dumps(dict(pFileList=f_arr, **pages)))

                    elif key == "uFileList":
                        f_arr = get_web_file_array(val, 1)
                        rpc_reply["uFileList"] = f_arr
                        rpc_reply["result"] = f_arr

                    elif key == "reqGcodeFile":
                        try:
                            v = int(val)
                            f_info = get_paged_files(v & 0xFFFF, v >> 16)
                            rows = get_app_file_rows(v & 0xFFFF, v >> 16)
                        except Exception:
                            f_info, rows = {"tf": 0, "fileinfo": "", "pageindex": 0}, []
                        # retGcodeFileInfo2: the same page as rows with pictures, as Creality's own printers send.
                        client.publish("v1/devices/me/attributes", json.dumps({"retGcodeFileInfo": f_info,
                                                                               "retGcodeFileInfo2": rows}))
                        rpc_reply.update({"retGcodeFileInfo": f_info, "retGcodeFileInfo2": rows, "result": f_info})

                    elif key == "setFeedratePct":
                        val_int = int(val)
                        send_gcode(f"M220 S{val_int}")
                        client.publish("v1/devices/me/telemetry", json.dumps({"curFeedratePct": val_int}))
                        rpc_reply.update({"setFeedratePct": val_int})

                    elif key == "setFlowratePct":
                        val_int = int(val)
                        send_gcode(f"M221 S{val_int}")
                        client.publish("v1/devices/me/telemetry", json.dumps({"curFlowratePct": val_int}))
                        rpc_reply.update({"setFlowratePct": val_int})

                    elif key == "opGcodeFile":
                        val_str = str(val)
                        scheme = re.match(r"^([a-zA-Z]+):(?=/)", val_str)
                        scheme = scheme.group(1).lower() if scheme else ""
                        if scheme == "deletebox" and method == "set":
                            # The app's delete button for one file: never a print.
                            rpc_reply.update({"opGcodeFile": val_str} if delete_printer_file(val_str) else {"opGcodeFile": val_str, "error": "refused"})
                            continue
                        if scheme == "renamebox" and method == "set":
                            rpc_reply.update({"opGcodeFile": val_str} if rename_box(val_str) else {"opGcodeFile": val_str, "error": "refused"})
                            continue
                        if scheme and scheme != "printbox":
                            log(f"[-] Ignoring opGcodeFile {val_str!r}: I don't know what '{scheme}:' asks for, so nothing was printed.")
                            rpc_reply.update({"opGcodeFile": val_str, "error": "unknown request"})
                            continue
                        fname = ""
                        for prefix in ("/local/", "/usb/"):
                            if prefix in val_str:
                                fname = val_str.split(prefix, 1)[-1].strip()
                                break
                        is_file_cmd = val_str.startswith(("/local", "/usb"))
                        if is_file_cmd and not fname:
                            # Never guess: an empty name used to start the newest file on disk.
                            log(f"[-] Ignoring opGcodeFile with no filename: {val_str!r}")
                            rpc_reply.update({"opGcodeFile": val_str, "error": "no filename"})
                            continue
                        if fname:
                            job = begin_start()
                            if job is None:
                                refuse_start(client, f"opGcodeFile {fname!r}")
                                rpc_reply.update({"opGcodeFile": val_str, "error": "printer busy"})
                                continue
                            PREV_PRINT.clear()
                            if not CURRENT_PRINT_ID:
                                CURRENT_PRINT_ID = str(uuid.uuid4()).replace("-", "")[:24]
                            PRINT_START_TIME = int(time.time())
                            IS_DOWNLOADING = True
                            DOWNLOAD_LOCK_TIME = time.time()
                            save_state_cache()

                            # Slots picked in the app/website for a file already on the printer.
                            local_cfs = params.get("filamentsList") if str(params.get("enableCfs", 0)) == "1" else None
                            calibrate = take_self_test()

                            def start_local(fname=fname, local_cfs=local_cfs, calibrate=calibrate, target=val_str, job=job):
                                started = False
                                try:
                                    ready_for_new_print(job)
                                    if local_cfs and CFS_MODE != "off":
                                        path = local_gcode_path(target)
                                        if path:
                                            apply_cfs_mapping(local_cfs, path)
                                    if calibrate:
                                        run_self_test()
                                    if job.get("cancel"):
                                        raise SendCancelled()
                                    started = start_print(fname)
                                except SendCancelled:
                                    log("[*] Print cancelled before it started.")
                                except Exception as e:
                                    log(f"[-] Could not start '{fname}': {redact_url_in(str(e))}")
                                finally:
                                    end_start(started)
                            # Calibrating takes minutes: don't block the MQTT thread.
                            threading.Thread(target=start_local, daemon=True).start()
                        LAST_ATTR_PAYLOAD = ""
                        client.publish("v1/devices/me/attributes", json.dumps({"opGcodeFile": val_str}))
                        rpc_reply.update({"opGcodeFile": val_str})

                    elif key == "isOnlySend":
                        continue  # read together with parseGCode

                    elif key == "modelFanPct":
                        try:
                            send_gcode(f"M106 S{int(round(max(0, min(100, float(val))) * 2.55))}")
                        except (TypeError, ValueError):
                            log(f"[-] Ignoring non-numeric modelFanPct: {val!r}")
                        LAST_ATTR_PAYLOAD = ""
                        rpc_reply["modelFanPct"] = val

                    elif key in ("caseFanPct", "auxiliaryFanPct"):
                        template = CASE_FAN_GCODE if key == "caseFanPct" else AUX_FAN_GCODE
                        try:
                            if template:
                                send_gcode(fan_gcode(template, val))
                                FAN_STATE[key] = int(round(float(val)))
                            else:
                                setting = "case_fan_gcode" if key == "caseFanPct" else "aux_fan_gcode"
                                log(f"[*] {key} slider used, but {setting} is not set in config.json.")
                        except (TypeError, ValueError):
                            log(f"[-] Ignoring non-numeric {key}: {val!r}")
                        LAST_ATTR_PAYLOAD = ""
                        rpc_reply[key] = val

                    elif key == "speedMode":
                        # 0 = custom (setFeedratePct in the same message does the work), 1 = Silent.
                        if str(val) == "1":
                            send_gcode(f"M220 S{SILENT_SPEED_PCT}")
                        FAN_STATE["speedMode"] = 1 if str(val) == "1" else 0
                        LAST_ATTR_PAYLOAD = ""
                        rpc_reply["speedMode"] = val

                    elif key == "deleteLocalFiles" and method == "set":
                        targets = list(dict.fromkeys(str(t) for t in (val if isinstance(val, list) else [val])))
                        if len(targets) > 100:
                            log(f"[-] Deleting only the first 100 of {len(targets)} files asked for.")
                        rpc_reply["deleteLocalFiles"] = [t for t in targets[:100] if delete_printer_file(t)]

                    elif key == "reNameGcode" and method == "set":
                        rpc_reply["reNameGcode"] = 1 if rename_printer_file(val) else 0

                    elif key == "autoRefill" and method == "set":
                        if str(val).strip() in ("0", "1"):
                            set_auto_refill(on=str(val).strip() == "1",
                                            groups=params.get("same_material") if "same_material" in params else None)
                        rpc_reply["autoRefill"] = val

                    elif key == "same_material" and method == "set" and "autoRefill" not in params:
                        set_auto_refill(groups=val)
                        rpc_reply["same_material"] = val

                    elif key == "excludeObjectIds":
                        ids = val if isinstance(val, list) else [x for x in re.split(r"[,\s]+", str(val)) if x]
                        objs = get_exclude_objects()
                        for i in ids:
                            try:
                                if int(i) < 0:
                                    raise IndexError(i)
                                name = objs[int(i)]["name"]
                            except (ValueError, IndexError, TypeError):
                                log(f"[-] Ignoring unknown object id {i!r}")
                                continue
                            if SAFE_OBJECT_NAME.fullmatch(name):
                                send_gcode(f"EXCLUDE_OBJECT NAME={name}")
                        rpc_reply["excludeObjectIds"] = val

                    elif key == "allPrintTime":
                        secs = total_print_time()
                        if secs is not None:
                            rpc_reply["allPrintTime"] = secs
                            rpc_reply["result"] = {"allPrintTime": secs}

                    elif key in ("cleanErr", "errorHandling"):
                        # "Clear error" in Creality Print: release a finished/failed print, like auto-clear
                        # does. Never touches a running print, and never restarts firmware.
                        try:
                            st = requests.get(f"{MOONRAKER}/printer/objects/query?print_stats", timeout=3).json()
                            state = st["result"]["status"]["print_stats"].get("state")
                        except Exception:
                            state = ""
                        if state in ("error", "complete", "cancelled"):
                            clear_finished_state(state)
                            LAST_ATTR_PAYLOAD = ""
                        rpc_reply[key] = val

                    elif key == "videoElapse":
                        on = str(val) == "1"
                        if timelapse_available() and set_timelapse(on):
                            FAN_STATE["videoElapse"] = 1 if on else 0
                        rpc_reply["videoElapse"] = FAN_STATE.get("videoElapse", 0) if timelapse_available() else 0

                    elif key == "spaceInfo":
                        mb = free_space_mb()
                        if mb is not None:
                            info = {"code": 0, "canUseSize": mb}
                            rpc_reply.update(info)
                            rpc_reply["result"] = info

                    elif key == "cancelParseGCode":
                        job = SEND_JOBS.get(safe_url(val))
                        if job is not None:
                            job["cancel"] = True
                        rpc_reply["cancelParseGCode"] = str(val)

                    elif key == "parseGCode" and str(params.get("isOnlySend", 0)) == "1":
                        # Creality Print's "Send" (and the Cloud Uploader's Send to Printer): download the
                        # file into the printer's files and never print it. Progress via queryParseGCode.
                        if is_https_link(val):
                            SEND_JOBS[safe_url(val)] = {"state": 1, "progress": 0, "t": time.time()}
                            threading.Thread(target=save_cloud_gcode, args=(str(val),), daemon=True).start()
                            rpc_reply.update({"parseGCode": str(val), "state": 1})
                        else:
                            log("[-] Ignoring parseGCode send without an https link.")
                            rpc_reply.update({"parseGCode": str(val), "state": 3})

                    elif key == "print" and str(val).strip().lower().startswith("http"):
                        if not is_https_link(val):
                            refuse_start(client, "a cloud print", "the download link is not https")
                            rpc_reply["error"] = "download link is not https"
                            continue
                        job = begin_start()
                        if job is None:
                            refuse_start(client, "a cloud print")
                            rpc_reply["error"] = "printer busy"
                            continue
                        PREV_PRINT.clear()
                        CLOUD_PRINT_URL = str(val)
                        IS_DOWNLOADING = True
                        DOWNLOAD_LOCK_TIME = time.time()
                        if not PRINT_START_TIME:
                            PRINT_START_TIME = int(time.time())
                        save_state_cache()
                        LAST_ATTR_PAYLOAD = ""
                        client.publish("v1/devices/me/attributes", json.dumps({"print": CLOUD_PRINT_URL}))
                        client.publish("v1/devices/me/telemetry", json.dumps({"dProgress": 0}))

                        cfs_list = params.get("filamentsList") if str(params.get("enableCfs", 0)) == "1" else None
                        calibrate = take_self_test()

                        def download_and_print(url, cfs_list=cfs_list, calibrate=calibrate, job=job):
                            started = False
                            tmp_files = []
                            body = None
                            try:
                                gcode_path, real_name = download_cloud_gcode(
                                    url, tmp_files, cancelled=lambda: job.get("cancel"),
                                    on_progress=lambda p: client.publish("v1/devices/me/telemetry", json.dumps({"dProgress": p})))

                                log(f"[+] Uploading '{real_name}' to Moonraker & starting print (printId={CURRENT_PRINT_ID})...")
                                client.publish("v1/devices/me/telemetry", json.dumps({"dProgress": 100}))
                                
                                # Clear leftover complete/cancel states (and check again that nothing is printing:
                                # someone may have started a print during a long download).
                                ready_for_new_print(job)

                                if cfs_list and CFS_MODE != "off":
                                    apply_cfs_mapping(cfs_list, gcode_path)

                                # With calibrate ticked: upload, calibrate, then start.
                                body = StreamingMultipart("file", real_name, gcode_path,
                                                          {"print": "false" if calibrate else "true"})
                                up = requests.post(
                                    f"{MOONRAKER}/server/files/upload",
                                    data=body,
                                    headers={"Content-Type": body.content_type},
                                    timeout=120
                                )
                                up.raise_for_status()
                                if calibrate:
                                    run_self_test()
                                    if job.get("cancel"):
                                        raise SendCancelled()
                                    started = start_print(real_name)
                                else:
                                    started = True
                            except SendCancelled:
                                log("[*] Print cancelled before it started.")
                            except DownloadError as de:
                                log(f"[-] The print was not started: {de}.")
                            except Exception as de:
                                log(f"[-] Download/Upload Error: {redact_url_in(str(de))}")
                            finally:
                                end_start(started)
                                if body is not None:
                                    body.close()
                                for p in tmp_files:
                                    try:
                                        os.remove(p)
                                    except OSError:
                                        pass
                                if not started:
                                    # Don't leave a half-done download on the app's screen.
                                    client.publish("v1/devices/me/telemetry", json.dumps({"dProgress": 0}))
                        threading.Thread(target=download_and_print, args=(str(val),), daemon=True).start()

                    elif key == "pause":
                        if int(val) == 1:
                            moonraker_post("/printer/print/pause")
                        else:
                            moonraker_post("/printer/print/resume")
                        LAST_ATTR_PAYLOAD = ""

                    elif key == "stop":
                        if int(val) == 1:
                            job = START_JOB
                            if job is not None:
                                job["cancel"] = True  # still downloading/calibrating: don't start it afterwards
                            moonraker_post("/printer/print/cancel")
                        LAST_ATTR_PAYLOAD = ""
                        client.publish("v1/devices/me/attributes", json.dumps({
                            "stop": 1, "state": 4, 
                            "printId": CURRENT_PRINT_ID,
                            "print": "", "filename": "", "printFileName": ""
                        }))

                    elif key in ["nozzleTemp", "nozzleTemp2", "bedTemp", "bedTemp2"]:
                        temp = as_temp(val)
                        if temp is None:
                            log(f"[-] Ignoring non-numeric {key}: {val!r}")
                        else:
                            send_gcode(f"{'M104' if key.startswith('nozzle') else 'M140'} S{temp}")
                        LAST_ATTR_PAYLOAD = ""

                    elif key == "fan":
                        CURRENT_FAN_STATE = int(val)
                        speed = int((CURRENT_FAN_STATE / 100.0) * 255) if CURRENT_FAN_STATE > 1 else (255 if CURRENT_FAN_STATE == 1 else 0)
                        send_gcode(f"M106 S{speed}")
                        LAST_ATTR_PAYLOAD = ""

                    elif key == "led":
                        CURRENT_LED_STATE = int(val)
                        LAST_ATTR_PAYLOAD = ""
                        led_cmd = LED_ON_GCODE if CURRENT_LED_STATE == 1 else LED_OFF_GCODE
                        if led_cmd:
                            send_gcode(led_cmd)
                        else:
                            log("[*] LED toggled in the app, but led_on_gcode/led_off_gcode are not set in config.json.")

                    elif key == "autohome":
                        val_str = str(val).lower()
                        if val_str == "z":
                            send_gcode("G28 Z\nG90")
                        elif val_str in ["xy", "x", "y", "1", "true"]:
                            send_gcode("G28 X Y\nG90")
                        else:
                            send_gcode("G28\nG90")
                        pos = get_klipper_pos()
                        LAST_ATTR_PAYLOAD = ""
                        client.publish("v1/devices/me/attributes", json.dumps({"curPosition": pos, "autohome": 1}))
                        rpc_reply.update({"curPosition": pos, "autohome": 1})

                    elif key == "gcodeCmd":
                        send_gcode(val)

                    elif key == "token":
                        ACTIVE_JWT_TOKEN = val
                        if 'livestream' in params:
                            try:
                                hdrs = {"X-Relay-Secret": VIDEO_RELAY_SECRET} if VIDEO_RELAY_SECRET else {}
                                requests.post(VIDEO_RELAY_URL, json={"token": val, "livestream": int(params.get("livestream", 1))},
                                              headers=hdrs, timeout=3)
                            except Exception:
                                pass

                    elif key == "livestream":
                        ACTIVE_LIVESTREAM = int(val)
                        LAST_ATTR_PAYLOAD = ""

            if "token" not in params and "jwtToken" not in params:
                client.publish(f"v1/devices/me/rpc/response/{req_id}", json.dumps(rpc_reply))
    except Exception as e:
        log(f"[-] RPC Error: {e}")

def main():
    global CURRENT_PRINT_ID, PRINT_START_TIME, CLOUD_PRINT_URL, IS_DOWNLOADING, DOWNLOAD_LOCK_TIME, LAST_LOGGED_STATE, LAST_ATTR_PAYLOAD
    load_state_cache()
    remove_old_temp_files()
    start_thumbnail_server()
    imported = import_cloud_device()
    if TB_TOKEN.startswith("CC_") and not JWT_TOKEN:
        log("[!] This bridge has not been signed in to Creality Cloud yet, so the cloud will refuse it. Run:")
        log(f"[!]   python3 {os.path.join(BASE_DIR, 'creality_login.py')} --config {CONFIG_PATH}")
    try:
        init_res = requests.get(f"{MOONRAKER}/printer/objects/query?print_stats", timeout=2)
        if init_res.status_code == 200:
            k_state = init_res.json()["result"]["status"]["print_stats"].get("state", "")
            if k_state not in ["printing", "paused"]:
                CURRENT_PRINT_ID = ""
                PRINT_START_TIME = 0
                CLOUD_PRINT_URL = ""
                save_state_cache()
                log("[*] Printer is not actively printing. Cleared stale state cache.")
    except Exception:
        pass

    log(f"[*] Initializing Creality Klipper Bridge ({PRINTER_NAME} as {PRINTER_MODEL})...")
    gates = get_mmu_gates()
    if gates:
        loaded = [f"{gate_to_slot(g['gate'])}={g['material']}#{g['color']}" for g in gates if g["loaded"]]
        log(f"[*] Multi-colour: Happy Hare MMU with {len(gates)} gates shown to the cloud as CFS. Loaded: {', '.join(loaded) or 'none'}")
    try:
        client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
    except AttributeError:
        client = mqtt.Client()

    def on_connect(client, userdata, flags, reason_code, *rest):
        # Subscribe here (not once at startup) so the subscription survives paho's auto-reconnects.
        if str(reason_code) in ("0", "Success"):
            client.subscribe("v1/devices/me/rpc/request/+")
        else:
            log(f"[-] MQTT broker refused the connection: {reason_code}")

    client.on_message = on_message
    client.on_connect = on_connect
    client.reconnect_delay_set(min_delay=2, max_delay=60)
    if MQTT_TLS:
        client.tls_set()

    # Retry here with backoff instead of exiting, so being offline doesn't
    # make systemd restart us (and re-hit importDevice) every 3 seconds.
    # Capped at 30 s: after a reboot Wi-Fi can take minutes, and a long wait
    # would leave the printer offline in the app well after the network is back.
    delay = 5
    while True:
        if not imported:
            imported = import_cloud_device()
        client.username_pw_set(TB_TOKEN)
        try:
            client.connect(BROKER, MQTT_PORT, 60)
            break
        except Exception as e:
            log(f"[-] MQTT connection failed ({e}); retrying in {delay}s")
            time.sleep(delay)
            delay = min(delay * 2, 30)
    client.loop_start()

    completion_timer = 0
    failed_polls = 0

    while True:
        try:
            try:
                res = requests.get(f"{MOONRAKER}/printer/objects/query?print_stats&display_status&toolhead&heater_bed&extruder&gcode_move", timeout=2)
                problem = "" if res.status_code == 200 else f"HTTP {res.status_code}"
            except requests.exceptions.RequestException as e:
                res, problem = None, type(e).__name__

            if not problem:
                if failed_polls >= OFFLINE_AFTER_POLLS:
                    log("[+] Moonraker is answering again.")
                failed_polls = 0
                data = res.json()["result"]["status"]

                p_stats = data.get("print_stats", {})
                d_stats = data.get("display_status", {})
                extruder = data.get("extruder", {})
                heater_bed = data.get("heater_bed", {})
                toolhead = data.get("toolhead", {})
                gcode_move = data.get("gcode_move", {})

                klipper_state = p_stats.get("state", "")
                safe_file = p_stats.get("filename", "")
                is_active_print = (klipper_state == "printing")

                # --- Expanded Auto-Clear Timer Logic ---
                clear_states = ["complete", "cancelled"] + (["error"] if AUTO_CLEAR_ERRORS else [])
                if AUTO_CLEAR_SECONDS >= 0 and klipper_state in clear_states:
                    if completion_timer == 0:
                        completion_timer = time.time()
                    elif time.time() - completion_timer > AUTO_CLEAR_SECONDS:
                        log(f"[*] Auto-clearing Klipper '{klipper_state}' state to release Cloud UI...")
                        clear_finished_state(klipper_state)
                        completion_timer = 0
                else:
                    completion_timer = 0

                if is_active_print and IS_DOWNLOADING:
                    IS_DOWNLOADING = False
                elif IS_DOWNLOADING and START_JOB is None and (time.time() - DOWNLOAD_LOCK_TIME > 45):
                    IS_DOWNLOADING = False

                state_code = 0
                if klipper_state == "printing": state_code = 1
                elif klipper_state == "complete": state_code = 2
                elif klipper_state == "error": state_code = 3
                elif klipper_state == "cancelled": state_code = 4
                elif klipper_state == "paused": state_code = 5

                if state_code not in [1, 2, 5]:
                    safe_file = ""

                if is_active_print and not CURRENT_PRINT_ID:
                    CURRENT_PRINT_ID = str(uuid.uuid4()).replace("-", "")[:24]
                    PRINT_START_TIME = int(time.time())
                    save_state_cache()
                    log(f"[*] Generated local UUID printId: {CURRENT_PRINT_ID}")

                noz_temp = round(float(extruder.get("temperature", 0.0) or 0.0), 1)
                bed_temp = round(float(heater_bed.get("temperature", 0.0) or 0.0), 1)
                target_noz = round(float(extruder.get("target", 0.0) or 0.0), 1)
                target_bed = round(float(heater_bed.get("target", 0.0) or 0.0), 1)
                
                sf = gcode_move.get("speed_factor")
                current_speed_pct = int(float(sf) * 100) if sf is not None else 100
                ef = gcode_move.get("extrude_factor")
                current_flow_pct = int(float(ef) * 100) if ef is not None else 100

                fan_pct = 0
                try:
                    fan_res = requests.get(f"{MOONRAKER}/printer/objects/query?fan", timeout=1)
                    if fan_res.status_code == 200:
                        f_spd = fan_res.json()["result"]["status"].get("fan", {}).get("speed")
                        fan_pct = int(float(f_spd) * 100) if f_spd is not None else 0
                except Exception:
                    pass

                is_homed = 1 if "xyz" in toolhead.get("homed_axes", "") else 0

                progress = float(d_stats.get("progress", 0.0) or 0.0)
                if state_code == 2:
                    progress = 1.0

                reported_progress = int(progress * 100) if state_code in [1, 2, 5] else 0

                pd = p_stats.get("print_duration")
                print_dur = float(pd) if pd is not None else 0.0
                time_left = 0
                if is_active_print and progress > 0.01:
                    time_left = int((print_dur / progress) - print_dur)

                layer_info = p_stats.get("info") or {}
                cl_val = layer_info.get("current_layer")
                raw_layer = int(cl_val) if cl_val is not None else -1
                # Real layer heights from the file's metadata, when Moonraker has them.
                layer_meta = get_layer_meta(p_stats.get("filename", "")) if state_code in [1, 2, 5] else {}

                if raw_layer >= 1:
                    current_layer = raw_layer
                else:
                    z_pos = 0.0
                    if "position" in toolhead and len(toolhead["position"]) >= 3:
                        z_pos = float(toolhead["position"][2])
                    current_layer = layer_at_z(z_pos, layer_meta) if z_pos > 0.05 else 1

                total = layer_info.get("total_layer") or layer_meta.get("layer_count")
                if total:
                    # Z-based guesses run high while probing or after the end-of-print lift.
                    current_layer = min(current_layer, int(total))
                    if raw_layer < 1 and state_code in [1, 5]:
                        # ...so also keep them in step with how far through the file we are.
                        current_layer = max(1, min(current_layer, int(progress * int(total)) + 1))

                if state_code not in [1, 2, 5]:
                    current_layer = 0  # idle: Z height says nothing about layers
                elif state_code == 2:
                    if total:
                        current_layer = int(total)
                    elif layer_meta.get("object_height"):
                        current_layer = layer_at_z(layer_meta["object_height"], layer_meta)
                    elif current_layer <= 1:
                        current_layer = 10  # last resort when nothing reports layers; the cloud UI wants >1

                filament_used_m = int(float(p_stats.get("filament_used", 0.0) or 0.0) / 1000.0)
                cur_pos_str = get_klipper_pos()

                if state_code != LAST_LOGGED_STATE:
                    log(f"[STATE CHANGE] Klipper='{klipper_state}' -> CloudState={state_code} | Progress={reported_progress}% | Layer={current_layer} | printId='{CURRENT_PRINT_ID}'")
                    LAST_LOGGED_STATE = state_code

                attr_payload = {
                    "connect": 1,
                    "state": state_code,
                    "mcu_is_print": 1 if is_active_print else 0,
                    "filename": safe_file,
                    "print": safe_file if state_code == 2 else (CLOUD_PRINT_URL if (CLOUD_PRINT_URL and state_code in [1, 5]) else safe_file),
                    "printFileName": safe_file,
                    "printId": CURRENT_PRINT_ID,
                    "printStartTime": str(PRINT_START_TIME) if PRINT_START_TIME else "",
                    "printProgress": reported_progress,
                    "dProgress": 100 if state_code in [1, 2, 5] else 0,
                    "setFeedratePct": current_speed_pct,
                    "feedratePct": current_speed_pct,
                    "curFeedratePct": current_speed_pct,
                    "curFlowratePct": current_flow_pct,
                    "printSpeed": current_speed_pct,
                    "print_speed": current_speed_pct,
                    "fan": fan_pct,
                    "fanSpeed": fan_pct,
                    "modelFanPct": fan_pct,
                    "layer": current_layer,
                    "autohome": is_homed,
                    "nozzleTemp": noz_temp,      
                    "bedTemp": bed_temp,         
                    "nozzleTemp2": target_noz,
                    "bedTemp2": target_bed,
                    "curPosition": cur_pos_str,
                    "model": PRINTER_MODEL,
                    "machineType": PRINTER_MODEL,
                    "deviceName": PRINTER_NAME,
                    "led_state": CURRENT_LED_STATE,
                    "video": 1 if VIDEO_ENABLED else 0
                }
                thumb = print_thumbnail(safe_file) if safe_file else ""
                attr_payload.update({"printFileImg": thumb, "cxy_thumbnail": thumb})
                attr_payload.update(cfs_presence())
                attr_payload.update({"caseFanPct": FAN_STATE["caseFanPct"], "auxiliaryFanPct": FAN_STATE["auxiliaryFanPct"],
                                     "speedMode": FAN_STATE["speedMode"], "videoElapse": FAN_STATE["videoElapse"],
                                     "features": device_features()})
                if SELF_TEST_GCODE:
                    # Lets the app/website offer its "calibrate" option for this printer.
                    attr_payload.update({"withSelfTest": 1, "enableSelfTest": 1 if SELF_TEST["on"] else 0})
                
                attr_json = json.dumps(attr_payload)
                if attr_json != LAST_ATTR_PAYLOAD:
                    client.publish("v1/devices/me/attributes", attr_json)
                    LAST_ATTR_PAYLOAD = attr_json

                client.publish("v1/devices/me/telemetry", json.dumps({
                    "nozzleTemp": noz_temp,
                    "bedTemp": bed_temp,
                    "printJobTime": int(print_dur),
                    "printLeftTime": time_left,
                    "printProgress": reported_progress,
                    "dProgress": 100 if state_code in [1, 2, 5] else 0,
                    "printId": CURRENT_PRINT_ID,
                    "curFeedratePct": current_speed_pct,
                    "curFlowratePct": current_flow_pct,
                    "printSpeed": current_speed_pct,
                    "feedratePct": current_speed_pct,
                    "fan": fan_pct,
                    "fanSpeed": fan_pct,
                    "layer": current_layer,
                    "curPosition": cur_pos_str,
                    "FilamentLen": filament_used_m,
                    "ConsumablesLen": filament_used_m
                }))

                if not IS_DOWNLOADING and klipper_state in ["standby", "ready"] and CURRENT_PRINT_ID:
                    log(f"[*] Printer returned to standby. Clearing printId: {CURRENT_PRINT_ID}")
                    CURRENT_PRINT_ID = ""
                    PRINT_START_TIME = 0
                    CLOUD_PRINT_URL = ""
                    save_state_cache()

            else:
                # A single slow answer is normal on a busy Pi, so only report it once it lasts.
                failed_polls += 1
                if failed_polls == OFFLINE_AFTER_POLLS:
                    log(f"[-] Moonraker/Klipper is not answering ({problem}). Telling the cloud the printer is idle until it is back.")
                    LAST_LOGGED_STATE = None
                if failed_polls >= OFFLINE_AFTER_POLLS:
                    LAST_ATTR_PAYLOAD = ""  # send everything again when it is back
                    client.publish("v1/devices/me/attributes", json.dumps({
                        "state": 0, "mcu_is_print": 0, "filename": "", "print": ""
                    }))

        except Exception as e:
            log(f"[-] Loop Crash: {e}\n{traceback.format_exc()}")

        time.sleep(2)

if __name__ == "__main__":
    main()