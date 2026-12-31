# Creality Cloud Universal Klipper Bridge & WebRTC Video Relay

> [!IMPORTANT]
> **Installed before 20 December 2026? Your next update needs one extra step.**
>
> The project's history was tidied that day, so updating an older copy stops with a git error such as
> `refusing to merge unrelated histories`. Your printer and settings are fine, and the bridge keeps running.
> When you're not printing, run these two commands once:
>
> ```
> cd ~/CrealityBridge && git fetch && git reset --hard origin/main
> ```
> ```
> sudo bash ~/CrealityBridge/install.sh --update
> ```
>
> This keeps your settings and sign-in, but undoes any changes you made to the bridge's own files. After that,
> updates work normally.
>
> **Using Happy Hare?** You need this update for multi-colour prints from Cloud Uploader 1.8.5, Workbench 1.3.4 and
> Model Browser 1.4.1 or newer, and for the app's CFS buttons (see **CFS buttons in the app** below).
>
> **File pictures in the app** need one nginx rule. `install.sh --update` adds it for you; if you updated another
> way, see **File pictures in the app** below.

Connect **any** Klipper/Moonraker 3D printer to the Creality Cloud ecosystem.

Whether you are running a fully custom Raspberry Pi/BTT CB1 build, or a closed-ecosystem device like the **Creality Sonic Pad** or **Nebula Pad**, this bridge translates native Klipper/Moonraker telemetry into Creality Cloud's MQTT protocol. It enables full remote control, slicing, and monitoring from the Creality Cloud mobile app or web browser.

> ⭐ **If it works for you, a star helps others find it.**

## ✨ Features

* **Universal Compatibility:** Works on any device running Moonraker (Raspberry Pi, CB1, TrueNAS/Proxmox VMs, Hacked Sonic Pad, Nebula Pad).

* **Native WebRTC Video:** Low-latency live video streaming directly to the Creality Cloud app (supports multiple camera rotations and remote video nodes).

* **Intelligent State Management:** Automatically clears Klipper "complete/cancelled" ghost states to prevent the app UI from freezing at 100%. Errors are left in place so you can read them in Mainsail/Fluidd (configurable, see below).

* **Robust Reconnection:** Built-in MQTT watchdog survives network dropouts and automatically resubscribes to command channels without requiring a reboot.

* **Human-Readable Filenames:** Automatically extracts the real model names from cloud G-code payloads instead of displaying random UUID strings.

* **Flagship Controls Unlocked:** Supports target temperatures, speed/flow overrides, LED controls, part cooling fans, and live Z-axis reporting.

* **Multi-colour (MMU as CFS):** With Happy Hare (ERCF, Tradrack, ...) and a multi-colour model (K2 Plus, K2 Pro, K2, Creality Hi, SPARKX i7), your gates show up as CFS slots, with their material and colour: gate 0 = T1A, gate 1 = T1B ... gate 4 = T2A. A multi-colour cloud print sets Happy Hare's tool-to-gate map (`MMU_TTG_MAP`) to the slots you chose, then starts.
  * Shows in the Creality Cloud phone app and on the website's Workbench, in the Creality Cloud Uploader and Cloud Browser OrcaSlicer plugins, and in cloud print dialogs.
  * The app's CFS buttons work too: edit a slot's filament, load and unload, and auto refill. See **CFS buttons in the app** below.

* **Print from the Workbench:** Files already on the printer can be printed from the Creality Cloud app or website. The bridge reads the file's filaments for the app, so multi-colour files can be mapped to CFS slots before printing.

* **Send without printing:** Creality Print's **Send** button (and the Cloud Uploader plugin's **Send to Printer (don't print)**) puts a file in the printer's file list without starting it, even while another print is running. Creality Print's free-space check and Cancel work too.
* **More Creality Print controls:** part, case and auxiliary fan sliders, Silent speed mode, renaming and deleting printer files (never the one printing), skipping objects, clearing a failed print, total print time, and timelapse on/off when [moonraker-timelapse](https://github.com/mainsail-crew/moonraker-timelapse) is installed.
* **Calibrate before printing:** Set `self_test_gcode` (see Optional Settings) and the app's and website's **calibrate** option runs it before the print.

## ⚙️ Installation

### Step 1: Add the device in the Creality Cloud app

1. Open the **Creality Cloud** mobile app.
2. Navigate to **Workbench** -> tap the **+** (Add Device) icon in the top right.
3. Select **Raspberry Pi** (OctoPrint).

That is all you need to do by hand. The installer signs you in to Creality Cloud, finds the printer, and
fetches its key automatically. You pick how to sign in:

* **Web browser** (works with Google, Apple, Facebook, X or email accounts): the installer prints a link.
  Open it on any computer or phone and sign in. The browser then shows a "can't reach localhost" page; that
  is expected. Copy the address from the address bar and paste it back into the installer.
* **Email and password**, typed once at a hidden prompt.

Your password is never saved; only the tokens are written to `config.json`.

> Prefer the old way? Choose option 2 in the installer to paste a `.tk` key file instead.
>
> Is your printer **not in the list** after signing in? Don't pick another one. Answer `0` and paste its key file: on the
> Creality Cloud website, open the Raspberry Pi printer and press **Download Key File**.

### Step 2: Run the Installer

SSH into your Klipper host device (e.g., your Sonic Pad or Raspberry Pi) and run the following commands:

```
git clone https://github.com/itsJaCaL/CrealityBridge.git
cd CrealityBridge
sudo bash install.sh

```

The interactive installer will ask you for:

* How to sign in (web browser, email and password, or a pasted `.tk` key file). On a reinstall, pressing Enter keeps your existing sign-in and saved answers.

* A display name for your printer.

* Your printer profile type (e.g., K2 Plus, K2 Pro, Creality Hi, SPARKX i7, K1 Max, Ender-3 V3). Creality Cloud keeps the model from a device's **first** registration; to change it, add a new Raspberry Pi in the app.

* Your installation mode (Telemetry Only, All-in-One with Video, or Remote Video Node).

* Your Moonraker and camera addresses. Typing just the IP (e.g. `192.168.1.160`) is fine; `http://` is added for you.

> **Raspberry Pi / other ARM boards (video):** the installer uses the system's OpenCV and PyAV (`python3-opencv`,
> `python3-av`) and builds a matching `aiortc` on the board, because pip's ready-made packages either have to be built
> for hours or don't match the system's libraries. Expect the video step to take several minutes on a
> Pi 3. Tested on Raspberry Pi OS Bookworm.

### On a rooted Sonic Pad or Nebula Pad with Creality's own system

`install.sh` needs systemd and apt, and Creality's system has neither. Use `install_pad.py` instead. You run it on your
**PC**, on the same network. It needs Python 3.8 or newer and ssh there (Windows 11 has ssh).

> Early version: only tested on a PC with a made-up pad, not on a real one yet.

1. Switch root on, on the pad's screen: **Configure > Other settings > Root account**. Write down the password.
2. Do Step 1 above, in the Creality Cloud app.
3. Download this repository on the PC, open a terminal in its folder, and run it with the pad's address:

```
python install_pad.py 192.168.1.50
```

It finds the printer on the pad (it asks when there is more than one), signs you in on the PC, and sends only the tokens
to the pad. Run it again to update: your settings and sign-in stay. If the new version does not start, the old one goes back.

```
python install_pad.py 192.168.1.50 --check
python install_pad.py 192.168.1.50 --remove
```

**Without a PC**, in PuTTY or another ssh window on the pad itself (these need Python 3.7 on it, no git):

```
C=$(find /usr /etc/ssl -name cacert.pem 2>/dev/null | head -n 1); [ -n "$C" ] && export SSL_CERT_FILE=$C
python3 -c "import urllib.request as u,zipfile,io; zipfile.ZipFile(io.BytesIO(u.urlopen('https://github.com/itsJaCaL/CrealityBridge/archive/main.zip').read())).extractall('/mnt/UDISK/jks-get')"
cd /mnt/UDISK && python3 jks-get/CrealityBridge-main/install_pad.py here
```

The first line looks for a certificate list on the pad, so the download can be checked. `/mnt/UDISK/jks-get` can go afterwards.

No video on the pad itself, and no file pictures in the app. A firmware update or factory reset can remove the bridge: run
it again. A Sonic Pad with Debian on it uses `install.sh`.

## 🔄 Updating

```
sudo bash ~/CrealityBridge/install.sh --update
```

This gets the latest version, reinstalls the video packages only if they changed or are broken, and restarts the
services. Your settings and sign-in are kept. If your copy is too old to know `--update`, run
`cd ~/CrealityBridge && git pull` once first.

**Installed before 20 December 2026?** Follow the one-off step at the top of this page first.

## 🩺 Something not working?

```
sudo bash ~/CrealityBridge/install.sh --check
```

This changes nothing. It tests the services, Moonraker, the camera, the video packages and the connection to
Creality, and says what to do about anything that fails. Tokens, names and addresses are left out of the report, so
you can paste it when asking for help.

If only the video is broken, this rebuilds it and keeps your settings and sign-in:

```
sudo bash ~/CrealityBridge/install.sh --repair-video
```

## 🛠️ Service Management

The installer runs the bridge as a background `systemd` service so it starts automatically when your printer boots up.

**Check Bridge Status/Logs:**

```
sudo systemctl status creality_bridge.service
sudo journalctl -u creality_bridge.service -f

```

**Check Video Relay Status/Logs (If installed):**

```
sudo systemctl status creality_video.service
sudo journalctl -u creality_video.service -f

```

**Restart Services:**

```
sudo systemctl restart creality_bridge.service
sudo systemctl restart creality_video.service

```

## 🔑 Re-authenticating

The key fetched at install time is short-lived (about a week), but the MQTT token it provisions is what the bridge keeps using. If the printer ever shows offline in the Creality app, sign in again:

```
python3 ~/CrealityBridge/bridge/creality_login.py --config ~/CrealityBridge/bridge/config.json
sudo systemctl restart creality_bridge.service
```

## 🔧 Optional Settings (`bridge/config.json`)

Edit these and restart the bridge (`sudo systemctl restart creality_bridge.service`). Reinstalling keeps them.

| Key | Default | What it does |
| --- | --- | --- |
| `led_on_gcode` / `led_off_gcode` | `""` (do nothing) | G-code for the app's LED button, e.g. `SET_LED LED=chamber WHITE=1` or `SET_PIN PIN=caselight VALUE=1`. |
| `auto_clear_seconds` | `8` | Seconds after a print completes or is cancelled before the bridge resets Klipper's print state for the app (with `SDCARD_RESET_FILE`, so a popup a macro shows at the end of a print stays open). `-1` turns auto-clear off. |
| `auto_clear_errors` | `false` | Also auto-clear Klipper `error` states. |
| `self_test_gcode` | `""` (option hidden) | G-code run before a cloud print when **calibrate** is ticked (Creality Cloud app/website, or the Cloud Uploader plugin), e.g. `G28\nBED_MESH_CALIBRATE` or your own macro. The bridge waits for it to finish, then starts the print. If your `START_PRINT` loads a saved mesh, it replaces this one: use a macro that fits your start G-code. |
| `case_fan_gcode` | `""` (slider does nothing) | G-code for the **case/chamber fan** slider in Creality Print. `{speed}` = 0.00-1.00, `{pct}` = 0-100, e.g. `SET_FAN_SPEED FAN=chamber_fan SPEED={speed}`. |
| `aux_fan_gcode` | `""` (slider does nothing) | Same for the **auxiliary fan** slider. |
| `silent_speed_pct` | `50` | Speed % for Creality's **Silent** speed mode. |
| `cfs_mode` | `auto` | `auto` shows a Happy Hare MMU to the cloud as CFS slots and applies the slot mapping of multi-colour prints. `off` disables it. |
| `max_download_mb` | `1024` | Biggest cloud file the bridge will download, in MB. |
| `max_unzipped_mb` | `4096` | Biggest size a cloud file may unzip to, in MB. Whatever the limits, a download stops before the storage drops below 100 MB free. |
| `allowed_download_sites` | `[]` (any public site) | Only download from these sites and their subdomains, e.g. `["crealitycloud.com"]`. Leave it empty unless you know which sites your region uses: a missing one stops cloud prints. |
| `cloud_previews` | `true` | Uploads each G-code file's thumbnail to Creality Cloud (once per picture), so the file list on the Creality Cloud website shows a picture for each file. `false` uploads nothing. |
| `thumbnail_port` | `7128` | The phone app and the new web workbench fetch file pictures from the printer itself, as they do from Creality's own printers. The bridge serves them on `127.0.0.1` at this port, and the installer adds one nginx rule that passes `/downloads/` on to it (see **File pictures in the app** below). `0` turns it off. |
| `mqtt_port` / `mqtt_tls` | `1883` / `false` | Creality's broker currently only offers plain MQTT on 1883, so commands and the device token are not encrypted in transit. These exist in case TLS becomes available. |

### CFS buttons in the app

With Happy Hare and `cfs_mode` left on `auto`, the buttons on the app's CFS screen work on your MMU. Slot T1A is
gate 0, T1B gate 1, T1C gate 2, T1D gate 3, T2A gate 4, and so on.

| Button in the app | What happens on the printer |
| --- | --- |
| **Edit a slot** (material, colour, name, brand, nozzle temperature) | Saved to that gate in Happy Hare (`MMU_GATE_MAP`). The temperature saved is the middle of the app's min and max. The slot shows it straight away, even if the gate is empty: an empty gate shows its material and colour, marked as empty. |
| **Load** | Heats to the app's temperature and loads that gate. If another gate is loaded, it is unloaded first. Uses `JKS_LOAD` / `JKS_UNLOAD` when the JaCaL Klipper Suite is installed, otherwise Happy Hare's `MMU_UNLOAD`, `MMU_SELECT` and `MMU_LOAD`. |
| **Unload** | Unloads the filament in the toolhead (`JKS_UNLOAD` or `MMU_UNLOAD`). Only for the gate that is actually loaded. |
| **Read RFID again** | Happy Hare has no RFID reader, so the slot list is just read again. Nothing moves. |
| **Auto refill** switch | Turns Happy Hare's EndlessSpool on or off. |
| **Same-material groups** | Sets EndlessSpool's groups, so a run-out carries on from another gate in the same group. |
| **External spool holder** | Not part of the MMU, so edits to it are ignored and it can't be loaded from the app. On a printer without an MMU, load and unload use `JKS_LOAD` / `JKS_UNLOAD` if you have them. |

Load and unload are refused, and the bridge log says why, while a print is running, paused or being started, while
Happy Hare is busy, or when the gate doesn't exist. Only one load or unload runs at a time.

### File pictures in the app

Creality's phone app and new web workbench load each file's picture straight from the printer, at
`http://<printer>/downloads/thumbnail/...`. On a Klipper printer, port 80 belongs to Mainsail or Fluidd, so the
installer adds one small nginx rule that passes only `/downloads/` (and `/humbnail/`) on to the bridge. Mainsail
and Fluidd work as before. The site file is backed up to `/etc/nginx/creality-bridge-backup/` first, and if nginx
doesn't accept the change it is put back straight away. `install.sh --update` sets it up for you. If you updated
some other way (for example by copying the bridge file), run the first command below once; the second takes it out
again:

```
sudo bash ~/CrealityBridge/bridge/bridge-thumbs-nginx.sh
sudo bash ~/CrealityBridge/bridge/bridge-thumbs-nginx.sh --remove
```

The pictures only load where the app can reach the printer, normally on the same home network.

### Video relay security

The relay's `/control` endpoint (port 8555) starts and stops the stream. In the All-in-One install it only listens on `127.0.0.1`.
A Remote Video Relay node (mode 3) listens on the network and requires a shared secret: its installer prints the secret,
and you enter it when installing the bridge (mode 1, remote relay). Both are stored as `control_secret` in
`video-relay/video_config.json` and `video_relay_secret` in `bridge/config.json`.

## 🗑️ Uninstallation

To cleanly remove the bridge, video relay, and all background services, simply run the installer with the uninstall flag:

```
cd ~/CrealityBridge
sudo bash install.sh --uninstall

```

The uninstaller offers to remove the 2 GB `/swapfile` the video installer creates on low-RAM boards (answer No if the swapfile is your own).
The `paho-mqtt` and `requests` pip packages are left installed because other tools may use them; remove them with `pip3 uninstall paho-mqtt requests` if you like.
System packages the video installer added (FFmpeg, its development libraries, and on ARM `python3-opencv` and `python3-av`) are also left in place for the same reason. pip's download cache can be cleared with `rm -rf ~/.cache/pip`.

## ☕ Support

CrealityBridge is free and open source. If it helped you, you can [buy me a spool on Ko-fi](https://ko-fi.com/itsjacal) ❤️

## 📝 License

Licensed under the [GNU General Public License v3.0](LICENSE). This project is provided as-is for the 3D printing community, with no warranty.

`config.json` and `video-relay/token_cache.json` contain your private connection tokens. The installer creates them readable only by your user (mode 600); keep them that way, and don't share them or commit them.