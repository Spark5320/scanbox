# ScanBox

Turn a vintage USB flatbed scanner into a self-hosted, standalone smart scanner powered by a **Raspberry Pi Zero W** (tested on **DietPi** with an **HP ScanJet 3400c**).

Scan directly to **Paperless-ngx** or download single/multi-page PDFs from a lightweight Web UI, trigger scans with physical GPIO buttons, share the scanner over the network via `saned`, and keep everything running 100% locally.

> **Transparency Note — 100% AI-Generated Code**
> Full disclosure: this entire project was built using AI. I did not write or manually review the underlying code—instead, I directed every feature, design choice, and fix based on what I actually needed, testing everything iteratively on real hardware until it worked reliably.
> Use it on a trusted local network, inspect the code yourself if you need strict security guarantees, and feel free to fork or improve it!

---

## Screenshots

| Dashboard & Quick Scan | Hardware, Wi-Fi & Updater |
| :---: | :---: |
| ![Dashboard](docs/screenshots/1.png) | ![Hardware](docs/screenshots/4.png) |

| GPIO Buttons & Buzzer | Paperless Queue |
| :---: | :---: |
| ![GPIO](docs/screenshots/3.png) | ![Queue](docs/screenshots/2.png) |

| Telemetry & Live Event Logs |
| :---: |
| ![Logs](docs/screenshots/5.png) |

---

## Features

* **Web UI & Quick Scan Console:** Single-page scans, multi-page batch builder (with page preview & 90° rotation), custom DPI/color/paper presets, multiple UI themes, and custom accent colors.
* **Paperless-ngx Integration & Offline Queue:** Direct API upload with automatic persistent SD queue—if Paperless-ngx is offline, PDFs are safely stored on the Pi and automatically retried and deleted once back online.
* **Physical GPIO Buttons & Piezo Buzzer:** Granular Short Click and Long Press mapping per button (DPI, color mode, scan area, destination), interactive button identification mode, and optional PWM/active buzzer sound themes.
* **CCFL Lamp & `niash` Driver Controls:** Auto-standby lamp countdown, manual pre-heat/turn-off, live toggle for the `niash` Fast Warmup patch, and software auto-contrast.
* **Skew Correction:** Fine-tune carriage tilt rotation directly from the UI (`-5.0°` to `+5.0°`).
* **Network Scanner Sharing (`saned`):** Toggle port `6566` sharing on/off from the UI to release USB and scan directly from desktop apps (e.g., NAPS2 / SANE).
* **Wi-Fi Manager & Emergency Hotspot:** Scan and switch Wi-Fi networks from the Web UI with fallback AP support (`HP-ScanJet-AP`).
* **Multi-Language Support (`locales/`):** Built-in English and Italian with automatic browser detection and live switching—add new languages by dropping a single JSON file in `locales/`.
* **One-Command Installer & Fork Updater:** Install dependencies and update directly from GitHub Releases or any community fork without losing your `config.env`, settings, stats, or pending queue.

---

## Quick Install / Update

Run as `root` on your Raspberry Pi (DietPi / Raspberry Pi OS / Debian):

```bash
curl -fsSL https://raw.githubusercontent.com/Spark5320/scanbox/main/install.sh | bash
```

What the installer does:
1. Checks and installs missing system dependencies (`python3`, `python3-pil`, `sane-utils`, `libsane1`, `python3-libgpiod`/`gpiod`, `usbutils`).
2. Downloads the latest GitHub Release (or default branch if no release exists) and verifies Python syntax with `py_compile`.
3. Installs files into `/opt/scanbox` while **preserving** your existing `config.env`, `settings.json`, `stats.json`, and `queue/`.
4. Configures and starts `scanbox.service` via `systemd`.

Once finished, open the Web UI at:

```text
http://<RASPBERRY_PI_IP>/
```

### Installing or Updating from a Fork

Anyone who forks this repository can install or update from their own repo in two ways:

* **From the terminal:**
```bash
curl -fsSL https://raw.githubusercontent.com/<USER>/<REPO>/main/install.sh | SCANBOX_REPO="<USER>/<REPO>" bash
```
* **From the Web UI:** Open the **Hardware** tab → **Updates & GitHub Forks**, enter `<USER>/<REPO>`, and click **Check for updates** / **Update now**.

---

## Configuration

* **Paperless-ngx Credentials:** Can be configured directly in the **Hardware** tab of the Web UI or in `/opt/scanbox/config.env` (see `config.env.example`).
* **Service Management:**
```bash
systemctl status scanbox
systemctl restart scanbox
journalctl -u scanbox -f
```
* **Local Data Preserved Across Updates:**
  * `/opt/scanbox/config.env` — Paperless URL & API token
  * `/opt/scanbox/settings.json` — UI theme, language, GPIO mappings, skew, lamp & updater settings
  * `/opt/scanbox/stats.json` — Scan counters and history charts
  * `/opt/scanbox/queue/` — Pending offline PDF uploads

---

## Adding a New Language

ScanBox automatically loads every `*.json` file inside `/opt/scanbox/locales/`.

1. Copy `locales/en.json` to `locales/<code>.json` (for example, `locales/de.json` or `locales/fr.json`).
2. Update `"_meta"` with your language code and display name:
```json
{
  "_meta": { "code": "de", "name": "Deutsch" },
  "exact": { "...": "..." },
  "patterns": [ ["^...$", "..."] ]
}
```
3. Restart `scanbox` (or refresh the Web UI): the new language will automatically appear in the language selector.

---

## Compatibility

* **Tested Setup:** Built and tested exclusively on a **Raspberry Pi Zero W** running **DietPi** (Debian-based) with an **HP ScanJet 3400c** (USB, SANE `niash` backend).
* **Other Raspberry Pi Models:** Should work out of the box on Pi Zero 2 W, 2, 3, and 4 (same 40-pin header and `/dev/gpiochip0`). **Raspberry Pi 5** is not officially supported because its RP1 controller uses a different GPIO chip.
* **Other Linux Boards / x86 PCs:** On Debian/Ubuntu-based systems, the Web UI, SANE scanning, and Paperless-ngx queue work normally; GPIO buttons and buzzer are automatically disabled if `/dev/gpiochip0` is not available.
* **Docker & Other Scanners:** Containers (Docker/Podman) and non-`niash` scanners are not officially tested. If you want to adapt ScanBox for other hardware, **forks are welcome**—you can install and update directly from your own fork via `install.sh` or the Web UI.

---

## Hardware & GPIO Wiring

* **Tested Setup:** Raspberry Pi Zero W (DietPi) + HP ScanJet 3400c (USB, SANE `niash` backend).
* **Physical Buttons & Piezo Buzzer:** To use the scanner's physical front-panel buttons (or external momentary switches) and optional piezo buzzer, solder/wire them directly to the Raspberry Pi GPIO pins expected by the code:

| Component | BCM GPIO | Physical Pin (40-pin header) | Second Wire | Notes |
| :--- | :---: | :---: | :---: | :--- |
| **Button 1** | `GPIO 27` | **Pin 13** | `GND` | Active-low (internal pull-up enabled) |
| **Button 2** | `GPIO 22` | **Pin 15** | `GND` | Active-low (internal pull-up enabled) |
| **Button 3** | `GPIO 17` | **Pin 11** | `GND` | Active-low (internal pull-up enabled) |
| **Piezo Buzzer** *(optional)* | `GPIO 18` | **Pin 12** | `GND` (e.g. **Pin 14**) | Connect `(+)` to GPIO and `(-)` to `GND`. Supports active or passive (PWM) buzzers; pin can be changed in the Web UI (`GPIO 18 / 23 / 24 / 25 / 4`). |

> **Tip:** Wire each button between its GPIO pin and any `GND` pin (for example Pin 6, 9, or 14)—no external pull-up resistors are required. If you are not sure which physical scanner button maps to which pin after soldering, use the **Identify buttons** tool in the **Buttons & Buzzer** tab to detect each press without triggering a scan.

### Wiring Diagram & Motherboard Speaker

| GPIO Wiring Diagram | PC Motherboard Piezo Speaker |
| :---: | :---: |
| ![GPIO Wiring](docs/hardware/wiring.jpeg) | ![Motherboard Piezo Speaker](docs/hardware/speaker.png) |
