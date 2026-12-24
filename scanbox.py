import re
#!/usr/bin/env python3
import ctypes
import ctypes.util
import glob
import io
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# --- Percorsi e configurazione ---
BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / "config.env"
SETTINGS_FILE = BASE_DIR / "settings.json"
STATS_FILE = BASE_DIR / "stats.json"
QUEUE_DIR = BASE_DIR / "queue"

if ENV_FILE.exists():
    for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

PAPERLESS_URL = os.environ.get("PAPERLESS_URL", "").rstrip("/")
PAPERLESS_TOKEN = os.environ.get("PAPERLESS_TOKEN", "")
PORT = int((os.environ.get("PORT") or "").strip() or "8080")

WORK_DIR = Path("/dev/shm/scanbox")
BATCH_DIR = WORK_DIR / "batch"
PDF_DIR = WORK_DIR / "pdfs"
LAST_PREVIEW = WORK_DIR / "last_preview.jpg"
MAX_STORED_PDFS = 8

for d in (BATCH_DIR, PDF_DIR, QUEUE_DIR):
    d.mkdir(parents=True, exist_ok=True)

# === I18N HELPERS ===
LOCALES_DIR = BASE_DIR / "locales"

def load_locales_bundle():
    available = []
    bundles = {}
    if LOCALES_DIR.is_dir():
        for fp in sorted(LOCALES_DIR.glob("*.json")):
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
                meta = data.get("_meta") or {}
                code = str(meta.get("code") or fp.stem).strip().lower()
                name = str(meta.get("name") or code.upper()).strip()
                available.append({"code": code, "name": name})
                bundles[code] = {
                    "exact": data.get("exact") or {},
                    "patterns": data.get("patterns") or [],
                }
            except Exception:
                continue
    if not any(x["code"] == "it" for x in available):
        available.insert(0, {"code": "it", "name": "Italiano"})
        bundles.setdefault("it", {"exact": {}, "patterns": []})
    available.sort(key=lambda x: (0 if x["code"] == "en" else (1 if x["code"] == "it" else 2), x["code"]))
    return {"selected": SETTINGS.get("ui_lang", "auto"), "available": available, "bundles": bundles}
# === END I18N HELPERS ===
# === UPDATER HELPERS ===
VERSION_FILE = BASE_DIR / "version.json"
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

def _read_local_version():
    if VERSION_FILE.exists():
        try:
            return json.loads(VERSION_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"repo": SETTINGS.get("update_repo", "Spark5320/scanbox"), "version": "local", "updated_at": ""}

def _gh_json(url, timeout=10):
    import urllib.request as _ur
    req = _ur.Request(url, headers={"User-Agent": "ScanBox-Updater", "Accept": "application/vnd.github+json"})
    with _ur.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))

def check_github_update(repo=None):
    import urllib.error as _ue
    target = str(repo or SETTINGS.get("update_repo") or "Spark5320/scanbox").strip()
    if not REPO_RE.match(target):
        return {"ok": False, "error": "Formato repository non valido (usa owner/repo)"}
    local = _read_local_version()
    rel_data = None
    try:
        rel_data = _gh_json(f"https://api.github.com/repos/{target}/releases/latest")
    except _ue.HTTPError as e:
        if e.code != 404:
            return {"ok": False, "error": f"GitHub HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}

    if rel_data and rel_data.get("tarball_url"):
        remote_ver = str(rel_data.get("tag_name") or "").strip()
        tar_url = rel_data["tarball_url"]
        source = "release"
        notes = str(rel_data.get("body") or "")[:400]
        html_url = rel_data.get("html_url") or f"https://github.com/{target}"
    else:
        try:
            rinfo = _gh_json(f"https://api.github.com/repos/{target}")
            branch = rinfo.get("default_branch") or "main"
            cinfo = _gh_json(f"https://api.github.com/repos/{target}/commits/{branch}")
            remote_ver = str(cinfo.get("sha") or "")[:7]
            tar_url = f"https://api.github.com/repos/{target}/tarball/{branch}"
            source = f"branch:{branch}"
            notes = str(((cinfo.get("commit") or {}).get("message") or "")).splitlines()[0][:200]
            html_url = cinfo.get("html_url") or f"https://github.com/{target}"
        except Exception as e:
            return {"ok": False, "error": str(e)}

    has_update = (local.get("repo") != target) or (local.get("version") != remote_ver)
    return {
        "ok": True,
        "repo": target,
        "local_repo": local.get("repo", ""),
        "local_version": local.get("version", "local"),
        "remote_version": remote_ver,
        "source": source,
        "tarball_url": tar_url,
        "html_url": html_url,
        "notes": notes,
        "has_update": has_update,
    }

def apply_github_update(repo=None):
    import py_compile as _pc
    import shutil as _sh
    import tarfile as _tf
    import tempfile as _tmp
    import urllib.request as _ur

    info = check_github_update(repo)
    if not info.get("ok"):
        return info

    target = info["repo"]
    tar_url = info["tarball_url"]
    tmp_dir = Path(_tmp.mkdtemp(prefix="scanbox-upd-"))
    try:
        tgz = tmp_dir / "src.tar.gz"
        req = _ur.Request(tar_url, headers={"User-Agent": "ScanBox-Updater"})
        with _ur.urlopen(req, timeout=30) as resp, open(tgz, "wb") as out:
            _sh.copyfileobj(resp, out)

        with _tf.open(tgz, "r:gz") as tf:
            tf.extractall(tmp_dir)

        dirs = [d for d in tmp_dir.iterdir() if d.is_dir()]
        if not dirs:
            return {"ok": False, "error": "Archivio vuoto"}
        src_root = dirs[0]
        new_py = src_root / "scanbox.py"
        if not new_py.exists():
            return {"ok": False, "error": "scanbox.py non trovato nel repository"}

        # Verifica sintassi prima di sovrascrivere
        _pc.compile(str(new_py), doraise=True)

        # Backup rapido + copia file di programma (preserva config.env, settings, stats, queue)
        cur_py = BASE_DIR / "scanbox.py"
        if cur_py.exists():
            _sh.copy2(cur_py, BASE_DIR / "scanbox.py.bak")
        _sh.copy2(new_py, cur_py)

        for fname in ("config.env.example", "scanbox.service", "install.sh"):
            fsrc = src_root / fname
            if fsrc.exists():
                _sh.copy2(fsrc, BASE_DIR / fname)
                if fname == "install.sh":
                    os.chmod(BASE_DIR / fname, 0o755)

        loc_src = src_root / "locales"
        if loc_src.is_dir():
            (BASE_DIR / "locales").mkdir(exist_ok=True)
            for lf in loc_src.glob("*.json"):
                _sh.copy2(lf, BASE_DIR / "locales" / lf.name)

        SETTINGS["update_repo"] = target
        if "save_settings" in globals():
            save_settings()
        elif "save_json_atomic" in globals() and "SETTINGS_FILE" in globals():
            save_json_atomic(SETTINGS_FILE, SETTINGS)

        VERSION_FILE.write_text(json.dumps({
            "repo": target,
            "version": info["remote_version"],
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }, indent=2) + "\n", encoding="utf-8")

        STATE.log(f"Aggiornamento applicato: {target} @ {info['remote_version']}. Riavvio servizio...", "ok")

        def _restart_later():
            time.sleep(1.5)
            subprocess.Popen(["systemctl", "restart", "scanbox"])

        threading.Thread(target=_restart_later, daemon=True).start()
        return {"ok": True, "repo": target, "version": info["remote_version"]}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        _sh.rmtree(tmp_dir, ignore_errors=True)
# === END UPDATER HELPERS ===

PAPER_PRESETS = {
    "A4": (0, 0, 210, 290),
    "A5": (0, 0, 148, 210),
    "Receipt": (0, 0, 105, 210),
    "Full": (0, 0, 220, 297),
}


def make_trigger(action, dpi=150, mode="Gray", paper="A4", upload=True, sound="default"):
    return {"action": action, "dpi": dpi, "mode": mode, "paper": paper, "upload": upload, "sound": sound}


DEFAULT_SETTINGS = {
    "skew_deg": 0.0,
    "default_dpi": int(os.environ.get("DEFAULT_DPI", "150")),
    "default_mode": os.environ.get("DEFAULT_MODE", "Gray"),
    "jpeg_quality": 85,
    "auto_contrast": True,
    "paper_preset": "A4",
    "custom_w": 210,
    "custom_h": 290,
    "lamp_auto_standby": True,
    "lamp_idle_timeout": int(os.environ.get("LAMP_IDLE_TIMEOUT", "600")),  # 10 min
    "niash_fast_warmup": False,
    "niash_warmup_sec": 8,
    "paperless_auto_upload": True,
    "title_prefix": "",
    "queue_retry_sec": 60,
    "long_press_ms": 1400,
    "buzzer_enabled": False,
    "buzzer_pin": 18,
    "buzzer_passive": True,
    "buzzer_freq": 2400,
    "buzzer_theme": "windows",
    "ui_theme": "liquid-glass",
    "ui_accent": "emerald",
    "ui_mode": "simple",
    "ui_lang": "auto",
    "update_repo": "Spark5320/scanbox",
    "btn_config": {
        "17": {
            "short": make_trigger("single_scan", 150, "Gray", "A4", True),
            "long": make_trigger("single_scan", 300, "Color", "A4", True),
        },
        "27": {
            "short": make_trigger("add_page", 150, "Gray", "A4", True),
            "long": make_trigger("clear_batch", 150, "Gray", "A4", True),
        },
        "22": {
            "short": make_trigger("finish_batch", 300, "Gray", "A4", True),
            "long": make_trigger("warmup_toggle", 150, "Gray", "A4", True),
        },
    },
}


def deep_merge_settings(defaults, loaded):
    out = json.loads(json.dumps(defaults))
    if not isinstance(loaded, dict):
        return out
    for k, v in loaded.items():
        if k == "btn_config" and isinstance(v, dict):
            for pin in ("17", "27", "22"):
                if isinstance(v.get(pin), dict):
                    for mode_k in ("short", "long"):
                        if isinstance(v[pin].get(mode_k), dict):
                            out["btn_config"][pin][mode_k].update(v[pin][mode_k])
        elif k in out:
            out[k] = v
    return out


def save_json_atomic(path, payload):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def load_settings():
    if SETTINGS_FILE.exists():
        try:
            return deep_merge_settings(DEFAULT_SETTINGS, json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass
    return json.loads(json.dumps(DEFAULT_SETTINGS))


def load_stats():
    base = {
        "total_pages": 0,
        "total_uploads": 0,
        "session_pages": 0,
        "cold_times": [],
        "warm_times": [],
        "mode_counts": {"Gray": 0, "Color": 0, "Lineart": 0},
        "recent_scans": [],
    }
    if STATS_FILE.exists():
        try:
            loaded = json.loads(STATS_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                base.update({k: v for k, v in loaded.items() if k in base})
        except Exception:
            pass
    base["session_pages"] = 0
    return base


SETTINGS = load_settings()


def _sync_paperless_env_file(url, token):
    env_path = Path("/opt/scanbox/config.env")
    if not env_path.exists():
        return
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
        out, has_u, has_t = [], False, False
        for ln in lines:
            if ln.startswith("PAPERLESS_URL="):
                out.append(f'PAPERLESS_URL="{url}"')
                has_u = True
            elif ln.startswith("PAPERLESS_TOKEN="):
                out.append(f'PAPERLESS_TOKEN="{token}"')
                has_t = True
            else:
                out.append(ln)
        if not has_u:
            out.append(f'PAPERLESS_URL="{url}"')
        if not has_t:
            out.append(f'PAPERLESS_TOKEN="{token}"')
        env_path.write_text("\n".join(out) + "\n", encoding="utf-8")
    except Exception:
        pass

def _set_paperless_credentials(url=None, token=None, sync_file=True):
    global PAPERLESS_URL, PAPERLESS_TOKEN
    if url is not None:
        PAPERLESS_URL = str(url).strip().rstrip("/")
        SETTINGS["paperless_url"] = PAPERLESS_URL
    if token is not None:
        PAPERLESS_TOKEN = str(token).strip()
        SETTINGS["paperless_token"] = PAPERLESS_TOKEN
    if sync_file:
        _sync_paperless_env_file(PAPERLESS_URL, PAPERLESS_TOKEN)

def _init_paperless_credentials():
    global PAPERLESS_URL, PAPERLESS_TOKEN
    u = str(SETTINGS.get("paperless_url") or "").strip().rstrip("/")
    t = str(SETTINGS.get("paperless_token") or "").strip()
    if u:
        PAPERLESS_URL = u
    elif PAPERLESS_URL:
        SETTINGS["paperless_url"] = str(PAPERLESS_URL).strip().rstrip("/")
    if t:
        PAPERLESS_TOKEN = t
    elif PAPERLESS_TOKEN:
        SETTINGS["paperless_token"] = str(PAPERLESS_TOKEN).strip()

def _test_paperless_conn(url=None, token=None):
    import urllib.request, urllib.error
    u = str(url).strip().rstrip("/") if (url is not None and str(url).strip()) else str(PAPERLESS_URL or "").strip().rstrip("/")
    t = str(token).strip() if (token is not None and str(token).strip()) else str(PAPERLESS_TOKEN or "").strip()
    if not u or not t:
        return {"ok": False, "error": "URL o Token mancanti"}
    if not u.startswith(("http://", "https://")):
        u = "http://" + u
    req = urllib.request.Request(f"{u}/api/documents/?page_size=1", headers={"Authorization": f"Token {t}", "Accept": "application/json"})
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return {"ok": True, "ms": int((time.monotonic() - t0) * 1000), "code": resp.status, "url": u}
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"HTTP {e.code} ({e.reason})"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# === WIFI MANAGER HELPERS ===
def _wifi_status_and_scan(do_scan=False):
    ap_active = Path("/run/scanbox-hostapd.pid").exists()
    iface = _detect_wifi_iface()
    ssid = ""
    ip_addr = ""
    try:
        ssid = _get_wifi_ssid_cached()
    except Exception:
        pass
    if iface:
        try:
            out = subprocess.check_output(["ip", "-4", "addr", "show", iface], text=True, stderr=subprocess.DEVNULL)
            m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", out)
            if m:
                ip_addr = m.group(1)
        except Exception:
            pass
    if not ip_addr:
        ip_addr = _get_primary_ip()
    nets = []
    scan_note = ""
    if not iface:
        scan_note = "Nessuna interfaccia Wi-Fi rilevata su questo dispositivo (modalità cablata/Ethernet)."
    elif do_scan:
        scanned = False
        try:
            import shutil
            if shutil.which("nmcli"):
                out = subprocess.check_output(["nmcli", "-t", "-f", "SSID,SIGNAL", "dev", "wifi", "list", "--rescan", "yes"], text=True, stderr=subprocess.DEVNULL, timeout=12)
                seen = set()
                for line in out.splitlines():
                    if ":" not in line:
                        continue
                    name, sig_s = line.rsplit(":", 1)
                    name = name.replace("\\:", ":").strip()
                    if not name or name in seen:
                        continue
                    seen.add(name)
                    sig_pct = int(sig_s) if sig_s.isdigit() else None
                    dbm = int(round((sig_pct / 2.0) - 100)) if sig_pct is not None else None
                    nets.append({"ssid": name, "dbm": dbm})
                nets.sort(key=lambda x: x["dbm"] if x["dbm"] is not None else -999, reverse=True)
                scanned = True
        except Exception:
            pass
        if not scanned:
            try:
                out = subprocess.check_output(["iwlist", iface, "scan"], text=True, stderr=subprocess.STDOUT, timeout=10)
                seen = set()
                for blk in out.split("Cell ")[1:]:
                    ms = re.search(r'ESSID:"([^"]+)"', blk)
                    if not ms:
                        continue
                    name = ms.group(1).strip()
                    if not name or name in seen or "\\x00" in name:
                        continue
                    seen.add(name)
                    mq = re.search(r"Signal level=(-?\d+)", blk)
                    sig = int(mq.group(1)) if mq else None
                    nets.append({"ssid": name, "dbm": sig})
                nets.sort(key=lambda x: x["dbm"] if x["dbm"] is not None else -999, reverse=True)
            except Exception:
                scan_note = "Scansione non disponibile in modalità Hotspot: inserisci il nome rete manualmente."
    return {"ap_active": ap_active, "ssid": ssid, "ip": ip_addr, "networks": nets, "note": scan_note}


def _detect_wifi_iface():
    env_if = os.environ.get("WIFI_IFACE", "").strip()
    if env_if and Path(f"/sys/class/net/{env_if}").exists():
        return env_if
    if Path("/sys/class/net/wlan0/wireless").exists():
        return "wlan0"
    net_dir = Path("/sys/class/net")
    if net_dir.is_dir():
        for entry in sorted(net_dir.iterdir()):
            if (entry / "wireless").exists():
                return entry.name
    return ""


def _get_primary_ip():
    try:
        out = subprocess.check_output(["hostname", "-I"], text=True, stderr=subprocess.DEVNULL, timeout=2).strip()
        if out:
            return out.split()[0]
    except Exception:
        pass
    return ""


def _is_nm_active():
    import shutil
    if not shutil.which("nmcli"):
        return False
    try:
        r = subprocess.run(["systemctl", "is-active", "NetworkManager"], capture_output=True, text=True, timeout=2)
        return r.stdout.strip() == "active"
    except Exception:
        return False


def _wifi_save_and_connect(ssid, psk):
    ssid = str(ssid or "").strip()
    psk = str(psk or "").strip()
    iface = _detect_wifi_iface()
    if not iface:
        raise RuntimeError("Nessuna interfaccia Wi-Fi rilevata su questo dispositivo.")
    if not ssid:
        raise RuntimeError("Inserisci il nome della rete Wi-Fi (SSID)")

    if _is_nm_active() and not Path("/run/scanbox-hostapd.pid").exists():
        def _apply_nm():
            time.sleep(1.0)
            try:
                cmd = ["nmcli", "dev", "wifi", "connect", ssid, "ifname", iface]
                if psk:
                    cmd += ["password", psk]
                subprocess.run(cmd, stderr=subprocess.DEVNULL, timeout=25)
            except Exception:
                pass
        threading.Thread(target=_apply_nm, daemon=True).start()
        return

    conf_path = Path("/etc/wpa_supplicant/wpa_supplicant.conf")
    if conf_path.exists():
        cur = conf_path.read_text(encoding="utf-8", errors="ignore")
        Path("/etc/wpa_supplicant/wpa_supplicant.conf.bak").write_text(cur, encoding="utf-8")
    else:
        cur = "country=IT\nctrl_interface=DIR=/var/run/wpa_supplicant GROUP=netdev\nupdate_config=1\n"

    # Rimuove eventuale blocco già esistente con lo stesso SSID
    esc_ssid = re.escape(ssid)
    cur = re.sub(rf'\n?network=\{{[^\}}]*ssid="{esc_ssid}"[^\}}]*\}}\n?', "\n", cur, flags=re.S)
    safe_s = ssid.replace('"', '\"')
    safe_p = psk.replace('"', '\"')
    if psk:
        block = f'\nnetwork={{\n    ssid="{safe_s}"\n    psk="{safe_p}"\n    priority=10\n}}\n'
    else:
        block = f'\nnetwork={{\n    ssid="{safe_s}"\n    key_mgmt=NONE\n    priority=10\n}}\n'
    conf_path.write_text(cur.rstrip() + "\n" + block, encoding="utf-8")

    def _apply_bg():
        time.sleep(1.5)
        try:
            if Path("/run/scanbox-hostapd.pid").exists():
                subprocess.run(["pkill", "-F", "/run/scanbox-hostapd.pid"], stderr=subprocess.DEVNULL)
                Path("/run/scanbox-hostapd.pid").unlink(missing_ok=True)
            if Path("/run/scanbox-dnsmasq.pid").exists():
                subprocess.run(["pkill", "-F", "/run/scanbox-dnsmasq.pid"], stderr=subprocess.DEVNULL)
                Path("/run/scanbox-dnsmasq.pid").unlink(missing_ok=True)
            subprocess.run(["ip", "addr", "flush", "dev", iface], stderr=subprocess.DEVNULL)
            subprocess.run(["systemctl", "restart", "networking"], stderr=subprocess.DEVNULL)
            if Path("/usr/local/sbin/scanbox-wifi-fallback.sh").exists():
                subprocess.run(["/usr/local/sbin/scanbox-wifi-fallback.sh"], stderr=subprocess.DEVNULL)
        except Exception:
            pass

    threading.Thread(target=_apply_bg, daemon=True).start()
# === END WIFI MANAGER HELPERS ===


# === WIFI SSID CACHE ===
_WIFI_SSID_CACHE = {"ts": 0.0, "val": ""}
def _get_wifi_ssid_cached():
    now = time.monotonic()
    if now - _WIFI_SSID_CACHE["ts"] < 8.0:
        return _WIFI_SSID_CACHE["val"]
    val = ""
    iface = _detect_wifi_iface()
    if Path("/run/scanbox-hostapd.pid").exists():
        val = "HP-ScanJet-AP"
    elif iface:
        # 1. wpa_cli (sempre presente su DietPi con wpa_supplicant)
        for cmd in (["/sbin/wpa_cli", "-i", iface, "status"], ["/usr/sbin/wpa_cli", "-i", iface, "status"], ["wpa_cli", "-i", iface, "status"]):
            try:
                out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL, timeout=2)
                m = re.search(r"^ssid=(.+)$", out, flags=re.M)
                if m and m.group(1).strip():
                    val = m.group(1).strip()
                    break
            except Exception:
                pass
        # 2. iw dev <iface> link
        if not val:
            for cmd in (["/sbin/iw", "dev", iface, "link"], ["/usr/sbin/iw", "dev", iface, "link"], ["iw", "dev", iface, "link"]):
                try:
                    out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL, timeout=2)
                    m = re.search(r"SSID:\s*(.+)", out)
                    if m and m.group(1).strip():
                        val = m.group(1).strip()
                        break
                except Exception:
                    pass
        # 3. nmcli (NetworkManager su Fedora/Ubuntu/Desktop Linux)
        if not val:
            try:
                out = subprocess.check_output(["nmcli", "-t", "-f", "ACTIVE,SSID", "dev", "wifi"], text=True, stderr=subprocess.DEVNULL, timeout=2)
                for line in out.splitlines():
                    if line.startswith("yes:") or line.startswith("sì:"):
                        cand = line.split(":", 1)[1].strip()
                        if cand:
                            val = cand
                            break
            except Exception:
                pass
        # 4. iwgetid
        if not val:
            for cmd in (["/sbin/iwgetid", "-r"], ["/usr/sbin/iwgetid", "-r"], ["iwgetid", "-r"]):
                try:
                    out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL, timeout=2).strip()
                    if out:
                        val = out
                        break
                except Exception:
                    pass
    _WIFI_SSID_CACHE["ts"] = now
    _WIFI_SSID_CACHE["val"] = val
    return val
# === END WIFI SSID CACHE ===


# === SKEW HELPER ===
def _apply_skew_correction(img):
    from PIL import Image as _PILImage
    try:
        deg = float(SETTINGS.get("skew_deg", 0.0) or 0.0)
    except Exception:
        deg = 0.0
    if abs(deg) < 0.05:
        return img
    deg = max(-5.0, min(5.0, deg))
    try:
        if img.mode == "1":
            resample = getattr(getattr(_PILImage, "Resampling", _PILImage), "NEAREST", _PILImage.NEAREST)
            fill = 1
        else:
            resample = getattr(getattr(_PILImage, "Resampling", _PILImage), "BICUBIC", _PILImage.BICUBIC)
            fill = (255, 255, 255) if img.mode == "RGB" else 255
        out = img.rotate(-deg, resample=resample, expand=False, fillcolor=fill)
        if "STATE" in globals():
            STATE.log(f"[SKEW] Applicata rotazione {deg:+.1f}° (mode={img.mode})", "info")
        return out
    except Exception as e:
        if "STATE" in globals():
            STATE.log(f"[SKEW] Errore rotazione: {e}", "warn")
        return img
# === END SKEW HELPER ===

def apply_niash_env():
    os.environ["NIASH_FAST_WARMUP"] = "1" if SETTINGS.get("niash_fast_warmup") else "0"
    os.environ["NIASH_WARMUP_SEC"] = str(max(0, min(30, int(SETTINGS.get("niash_warmup_sec", 8)))))
    _init_paperless_credentials()


apply_niash_env()


def detect_niash_patch():
    candidates = (
        glob.glob("/usr/lib/*/sane/libsane-niash.so.1*")
        + glob.glob("/usr/lib/sane/libsane-niash.so.1*")
        + glob.glob("/usr/lib64/sane/libsane-niash.so.1*")
    )
    checked = set()
    for p in candidates:
        if p.endswith(".stock") or p.endswith(".bak"):
            continue
        real = os.path.realpath(p)
        if real in checked or not os.path.isfile(real):
            continue
        checked.add(real)
        try:
            with open(real, "rb") as f:
                if b"NIASH_FAST_WARMUP" in f.read():
                    return {"installed": True, "path": real}
        except Exception:
            pass
    return {"installed": False, "path": next(iter(checked), "")}


def check_saned_status():
    try:
        r = subprocess.run(["systemctl", "is-active", "saned.socket"], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() == "active"
    except Exception:
        return False


def _detect_gpio_chip():
    env_chip = os.environ.get("GPIO_CHIP", "").strip()
    if env_chip:
        return env_chip if Path(env_chip).exists() else None
    chips = sorted(glob.glob("/dev/gpiochip*"))
    if not chips:
        return None
    # Preferisce RP1 su Raspberry Pi 5 o pinctrl-bcm* su Pi Zero/2/3/4
    for ch in chips:
        name = Path(ch).name
        try:
            label = Path(f"/sys/bus/gpio/devices/{name}/label").read_text(encoding="utf-8", errors="ignore").strip().lower()
            if "rp1" in label or "bcm" in label:
                return ch
        except Exception:
            pass
    # Su PC x86 senza device-tree non usa il gpiochip interno del chipset (es. pinctrl_amd)
    if not Path("/proc/device-tree/model").exists():
        return None
    return "/dev/gpiochip0" if Path("/dev/gpiochip0").exists() else chips[0]


# --- Controller Buzzer piezo attivo opzionale (GPIO configurabile) ---
class BuzzerController:
    def __init__(self):
        self.lock = threading.Lock()
        self.pin = None
        self.backend = None
        self.req = None
        self.line = None

    def _release(self):
        try:
            if self.req is not None:
                self.req.release()
        except Exception:
            pass
        try:
            if self.line is not None:
                self.line.release()
        except Exception:
            pass
        self.req = None
        self.line = None
        self.backend = None
        self.pin = None

    def _ensure_pin(self, pin):
        if self.pin == pin and self.backend is not None:
            return True
        self._release()
        try:
            import gpiod
            if hasattr(gpiod, "request_lines"):
                chip_path = _detect_gpio_chip()
                if not chip_path:
                    return False
                self.req = gpiod.request_lines(
                    chip_path,
                    consumer="scanbox-buzzer",
                    config={
                        pin: gpiod.LineSettings(
                            direction=gpiod.line.Direction.OUTPUT,
                            output_value=gpiod.line.Value.INACTIVE,
                        )
                    },
                )
                self.backend = "gpiod2"
                self.pin = pin
                return True
            else:
                chip = gpiod.Chip("gpiochip0")
                line = chip.get_line(pin)
                line.request(consumer="scanbox-buzzer", type=gpiod.LINE_REQ_DIR_OUT, default_vals=[0])
                self.line = line
                self.backend = "gpiod1"
                self.pin = pin
                return True
        except Exception:
            try:
                import RPi.GPIO as GPIO
                GPIO.setwarnings(False)
                GPIO.setmode(GPIO.BCM)
                GPIO.setup(pin, GPIO.OUT, initial=GPIO.LOW)
                self.backend = "rpigpio"
                self.pin = pin
                return True
            except Exception:
                return False

    def _set(self, high):
        if self.backend == "gpiod2" and self.req is not None:
            import gpiod
            self.req.set_value(self.pin, gpiod.line.Value.ACTIVE if high else gpiod.line.Value.INACTIVE)
        elif self.backend == "gpiod1" and self.line is not None:
            self.line.set_value(1 if high else 0)
        elif self.backend == "rpigpio":
            import RPi.GPIO as GPIO
            GPIO.output(self.pin, GPIO.HIGH if high else GPIO.LOW)

    BUZZER_THEMES = {
        "bios": None,
        "macos": {
            "click": [(2349, 0.025, 0.0)],
            "long":  [(1760, 0.035, 0.02), (2637, 0.055, 0.0)],
            "ok":    [(1568, 0.055, 0.02), (2093, 0.055, 0.02), (2637, 0.095, 0.0)],
            "err":   [(1480, 0.06, 0.03), (1175, 0.11, 0.0)],
            "power": [(1319, 0.05, 0.015), (1760, 0.05, 0.015), (2637, 0.11, 0.0)],
        },
        "windows": {
            "click": [(2093, 0.022, 0.0)],
            "long":  [(1760, 0.04, 0.02), (2217, 0.055, 0.0)],
            "ok":    [(1568, 0.05, 0.02), (1976, 0.05, 0.02), (2349, 0.05, 0.02), (3136, 0.095, 0.0)],
            "err":   [(1568, 0.065, 0.03), (1175, 0.065, 0.03), (1047, 0.11, 0.0)],
            "power": [(2093, 0.055, 0.025), (1568, 0.055, 0.025), (1319, 0.095, 0.0)],
        },
        "linux": {
            "click": [(1976, 0.02, 0.0)],
            "long":  [(1568, 0.03, 0.025), (2093, 0.04, 0.0)],
            "ok":    [(1760, 0.04, 0.025), (2349, 0.075, 0.0)],
            "err":   [(1319, 0.08, 0.03), (1047, 0.10, 0.0)],
            "power": [(1760, 0.045, 0.025), (1319, 0.065, 0.0)],
        },
        "retro": {
            "click": [(2637, 0.022, 0.0)],
            "long":  [(1976, 0.035, 0.01), (2637, 0.065, 0.0)],
            "ok":    [(1976, 0.045, 0.01), (2637, 0.045, 0.01), (3136, 0.045, 0.01), (3951, 0.095, 0.0)],
            "err":   [(1976, 0.045, 0.015), (1865, 0.045, 0.015), (1760, 0.045, 0.015), (1319, 0.11, 0.0)],
            "power": [(1319, 0.04, 0.01), (1568, 0.04, 0.01), (2637, 0.04, 0.01), (2093, 0.04, 0.01), (2349, 0.04, 0.01), (3136, 0.085, 0.0)],
        },
        "scifi": {
            "click": [(2400, 0.018, 0.008), (3200, 0.018, 0.0)],
            "long":  [(1800, 0.025, 0.01), (2600, 0.025, 0.01), (3400, 0.035, 0.0)],
            "ok":    [(2000, 0.025, 0.01), (2800, 0.025, 0.01), (2200, 0.025, 0.01), (3500, 0.06, 0.0)],
            "err":   [(2600, 0.035, 0.015), (1700, 0.035, 0.015), (1200, 0.09, 0.0)],
            "power": [(3200, 0.025, 0.01), (2400, 0.025, 0.01), (1600, 0.055, 0.0)],
        },
        "subtle": {
            "click": [(2048, 0.012, 0.0)],
            "long":  [(2048, 0.014, 0.025), (2400, 0.018, 0.0)],
            "ok":    [(2048, 0.016, 0.03), (2600, 0.022, 0.0)],
            "err":   [(1600, 0.03, 0.03), (1300, 0.045, 0.0)],
            "power": [(2200, 0.02, 0.03), (1800, 0.02, 0.0)],
        },
    }

    def _play_hwpwm(self, notes):
        import os
        base = "/sys/class/pwm/pwmchip0"
        pwm = base + "/pwm0"
        if not os.path.isdir(pwm):
            with open(base + "/export", "w") as f: f.write("0")
            time.sleep(0.05)
        try:
            for freq_hz, on_s, off_s in notes:
                freq = max(300, min(8000, int(freq_hz or 2048)))
                period = int(1000000000 // freq)
                with open(pwm + "/enable", "w") as f: f.write("0")
                try:
                    with open(pwm + "/duty_cycle", "w") as f: f.write("0")
                except OSError:
                    pass
                with open(pwm + "/period", "w") as f: f.write(str(period))
                with open(pwm + "/duty_cycle", "w") as f: f.write(str(period // 2))
                with open(pwm + "/enable", "w") as f: f.write("1")
                time.sleep(on_s)
                with open(pwm + "/enable", "w") as f: f.write("0")
                if off_s > 0:
                    time.sleep(off_s)
        finally:
            with open(pwm + "/enable", "w") as f: f.write("0")

    def _emit_tone(self, dur_s, freq_hz=2048):
        if not SETTINGS.get("buzzer_passive", True):
            self._set(True); time.sleep(dur_s); self._set(False); return
        half = 0.5 / max(300, min(8000, int(freq_hz or 2048)))
        end = time.monotonic() + dur_s
        while time.monotonic() < end:
            self._set(True); time.sleep(half)
            self._set(False); time.sleep(half)
        self._set(False)

    def beep(self, pattern="click", force=False, theme=None):
        import os, threading
        if not force and not SETTINGS.get("buzzer_enabled"):
            return
        pin = int(SETTINGS.get("buzzer_pin", 18))
        tname = theme or SETTINGS.get("buzzer_theme", "windows")
        base_f = max(400, min(6000, int(SETTINGS.get("buzzer_freq", 2048))))
        tmap = self.BUZZER_THEMES.get(tname)
        if not tmap:
            bios = {
                "click": [(base_f, 0.03, 0.0)],
                "long":  [(base_f, 0.03, 0.035), (base_f, 0.045, 0.0)],
                "ok":    [(base_f, 0.035, 0.04), (base_f, 0.055, 0.0)],
                "err":   [(base_f, 0.05, 0.04), (base_f, 0.05, 0.04), (base_f, 0.09, 0.0)],
                "power": [(base_f, 0.06, 0.04), (base_f, 0.035, 0.0)],
            }
            notes = bios.get(pattern, bios["click"])
        else:
            notes = tmap.get(pattern, tmap["click"])

        def _play():
            with self.lock:
                if pin == 18 and SETTINGS.get("buzzer_passive", True) and os.path.isdir("/sys/class/pwm/pwmchip0"):
                    self._release()
                    try: self._play_hwpwm(notes)
                    except Exception as _e: print("PWM_ERR:", _e, flush=True)
                    return
                if not self._ensure_pin(pin):
                    return
                try:
                    for fhz, on_s, off_s in notes:
                        self._emit_tone(on_s, fhz)
                        if off_s > 0: time.sleep(off_s)
                except Exception:
                    self._release()

        threading.Thread(target=_play, daemon=True).start()



    def close(self):
        with self.lock:
            self._release()


BUZZER = BuzzerController()


# --- Telemetria Raspberry Pi Zero W (/proc e /sys) ---
class SystemTelemetry:
    def __init__(self):
        self.prev_total = 0
        self.prev_idle = 0
        self.cpu_pct = 0.0

    def _read_cpu(self):
        try:
            line = Path("/proc/stat").read_text().splitlines()[0]
            nums = [int(x) for x in line.split()[1:9]]
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            total = sum(nums)
            if self.prev_total > 0 and total > self.prev_total:
                self.cpu_pct = round(max(0.0, min(100.0, 100.0 * (1.0 - (idle - self.prev_idle) / (total - self.prev_total)))), 1)
            self.prev_total = total
            self.prev_idle = idle
        except Exception:
            pass
        return self.cpu_pct

    def sample(self):
        cpu = self._read_cpu()
        load1 = 0.0
        try:
            load1 = round(os.getloadavg()[0], 2)
        except Exception:
            pass

        temp_c = None
        try:
            for tz in sorted(Path("/sys/class/thermal").glob("thermal_zone*")):
                tname = (tz / "type").read_text(errors="ignore").strip().lower() if (tz / "type").exists() else ""
                if any(k in tname for k in ("cpu", "x86_pkg", "soc", "core", "k10temp")):
                    val = int((tz / "temp").read_text().strip()) / 1000.0
                    if 5.0 <= val <= 125.0:
                        temp_c = round(val, 1)
                        break
            if temp_c is None:
                for hw in sorted(Path("/sys/class/hwmon").glob("hwmon*")):
                    hname = (hw / "name").read_text(errors="ignore").strip().lower() if (hw / "name").exists() else ""
                    if any(k in hname for k in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "acpitz")):
                        tfile = hw / "temp1_input"
                        if tfile.exists():
                            val = int(tfile.read_text().strip()) / 1000.0
                            if 5.0 <= val <= 125.0:
                                temp_c = round(val, 1)
                                break
            if temp_c is None and Path("/sys/class/thermal/thermal_zone0/temp").exists():
                val = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text().strip()) / 1000.0
                if 5.0 <= val <= 125.0:
                    temp_c = round(val, 1)
        except Exception:
            pass

        ram_total_mb = ram_used_mb = 0
        try:
            mem = {}
            for l in Path("/proc/meminfo").read_text().splitlines():
                parts = l.split(":")
                if len(parts) == 2:
                    mem[parts[0]] = int(parts[1].strip().split()[0])
            tot = mem.get("MemTotal", 0)
            avail = mem.get("MemAvailable", mem.get("MemFree", 0))
            ram_total_mb = round(tot / 1024)
            ram_used_mb = round((tot - avail) / 1024)
        except Exception:
            pass

        shm_used_mb = 0.0
        shm_total_mb = 0
        try:
            st = os.statvfs("/dev/shm")
            shm_total_mb = round((st.f_blocks * st.f_frsize) / (1024 * 1024))
            shm_used_mb = round(((st.f_blocks - st.f_bavail) * st.f_frsize) / (1024 * 1024), 1)
        except Exception:
            pass

        sd_free_mb = 0
        try:
            st_sd = os.statvfs(str(BASE_DIR))
            sd_free_mb = round((st_sd.f_bavail * st_sd.f_frsize) / (1024 * 1024))
        except Exception:
            pass

        wifi_dbm = wifi_pct = None
        try:
            for l in Path("/proc/net/wireless").read_text().splitlines()[2:]:
                if ":" in l:
                    cols = l.split(":")[1].split()
                    if len(cols) >= 3:
                        sig = int(float(cols[2].rstrip(".")))
                        wifi_dbm = sig - 256 if sig > 0 else sig
                        wifi_pct = max(0, min(100, int(2 * (wifi_dbm + 100))))
                        break
        except Exception:
            pass

        uptime_sec = 0
        try:
            uptime_sec = int(float(Path("/proc/uptime").read_text().split()[0]))
        except Exception:
            pass

        return {
            "cpu_pct": cpu,
            "load1": load1,
            "temp_c": temp_c,
            "ram_used_mb": ram_used_mb,
            "ram_total_mb": ram_total_mb,
            "shm_used_mb": shm_used_mb,
            "shm_total_mb": shm_total_mb,
            "sd_free_mb": sd_free_mb,
            "wifi_dbm": wifi_dbm,
            "wifi_pct": wifi_pct,
            "uptime_sec": uptime_sec,
        }


TELEMETRY = SystemTelemetry()


# --- Wrapper libsane.so.1 via ctypes (sessione persistente) ---
SANE_STATUS_GOOD = 0
SANE_STATUS_EOF = 5
SANE_ACTION_GET_VALUE = 0
SANE_ACTION_SET_VALUE = 1
SANE_TYPE_INT = 1
SANE_TYPE_FIXED = 2
SANE_TYPE_STRING = 3
SANE_FRAME_GRAY = 0
SANE_FRAME_RGB = 1


class SANE_Device(ctypes.Structure):
    _fields_ = [("name", ctypes.c_char_p), ("vendor", ctypes.c_char_p), ("model", ctypes.c_char_p), ("type", ctypes.c_char_p)]


class SANE_Option_Descriptor(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_char_p), ("title", ctypes.c_char_p), ("desc", ctypes.c_char_p),
        ("type", ctypes.c_int), ("unit", ctypes.c_int), ("size", ctypes.c_int),
        ("cap", ctypes.c_int), ("constraint_type", ctypes.c_int), ("constraint", ctypes.c_void_p),
    ]


class SANE_Parameters(ctypes.Structure):
    _fields_ = [
        ("format", ctypes.c_int), ("last_frame", ctypes.c_int), ("bytes_per_line", ctypes.c_int),
        ("pixels_per_line", ctypes.c_int), ("lines", ctypes.c_int), ("depth", ctypes.c_int),
    ]


class PersistentSaneScanner:
    def __init__(self):
        self.lib = None
        self.inited = False
        self.handle = None
        self.dev_name = None
        self.options = {}
        self.last_used = 0.0
        self.warmed_since = 0.0

    def _load_lib(self):
        if self.lib is not None:
            return
        try:
            lib = ctypes.CDLL("libsane.so.1")
        except OSError:
            found = ctypes.util.find_library("sane")
            if not found:
                raise RuntimeError("libsane.so.1 non trovata")
            lib = ctypes.CDLL(found)

        lib.sane_init.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_void_p]
        lib.sane_init.restype = ctypes.c_int
        lib.sane_exit.argtypes = []
        lib.sane_exit.restype = None
        lib.sane_get_devices.argtypes = [ctypes.POINTER(ctypes.POINTER(ctypes.POINTER(SANE_Device))), ctypes.c_int]
        lib.sane_get_devices.restype = ctypes.c_int
        lib.sane_open.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
        lib.sane_open.restype = ctypes.c_int
        lib.sane_close.argtypes = [ctypes.c_void_p]
        lib.sane_close.restype = None
        lib.sane_get_option_descriptor.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.sane_get_option_descriptor.restype = ctypes.POINTER(SANE_Option_Descriptor)
        lib.sane_control_option.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        lib.sane_control_option.restype = ctypes.c_int
        lib.sane_get_parameters.argtypes = [ctypes.c_void_p, ctypes.POINTER(SANE_Parameters)]
        lib.sane_get_parameters.restype = ctypes.c_int
        lib.sane_start.argtypes = [ctypes.c_void_p]
        lib.sane_start.restype = ctypes.c_int
        lib.sane_read.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        lib.sane_read.restype = ctypes.c_int
        lib.sane_cancel.argtypes = [ctypes.c_void_p]
        lib.sane_cancel.restype = None
        lib.sane_strstatus.argtypes = [ctypes.c_int]
        lib.sane_strstatus.restype = ctypes.c_char_p
        self.lib = lib

    def _err(self, st):
        return self.lib.sane_strstatus(st).decode("utf-8", errors="ignore")

    @property
    def is_open(self):
        return self.handle is not None

    def open(self, force_reinit=False):
        self._load_lib()
        if force_reinit:
            self.close(exit_sane=True)
        if not self.inited:
            ver = ctypes.c_int(0)
            st = self.lib.sane_init(ctypes.byref(ver), None)
            if st != SANE_STATUS_GOOD:
                raise RuntimeError(f"sane_init fallita: {self._err(st)}")
            self.inited = True
        if self.handle is not None:
            return self.dev_name

        dev_list = ctypes.POINTER(ctypes.POINTER(SANE_Device))()
        st = self.lib.sane_get_devices(ctypes.byref(dev_list), 1)
        if st != SANE_STATUS_GOOD:
            raise RuntimeError(f"sane_get_devices fallita: {self._err(st)}")

        names = []
        i = 0
        while dev_list and dev_list[i]:
            names.append(dev_list[i].contents.name.decode("utf-8", errors="ignore"))
            i += 1
        if not names:
            raise RuntimeError("Scanner non rilevato via USB (controlla lsusb)")

        chosen = next((n for n in names if n.startswith("niash:")), names[0])
        handle = ctypes.c_void_p()
        st = self.lib.sane_open(chosen.encode("utf-8"), ctypes.byref(handle))
        if st != SANE_STATUS_GOOD:
            raise RuntimeError(f"sane_open({chosen}) fallita: {self._err(st)}")

        self.handle = handle
        self.dev_name = chosen
        self._load_options()
        now = time.monotonic()
        self.last_used = now
        self.warmed_since = now
        return chosen

    def _load_options(self):
        self.options = {}
        num_opts = ctypes.c_int(0)
        if self.lib.sane_control_option(self.handle, 0, SANE_ACTION_GET_VALUE, ctypes.byref(num_opts), None) != SANE_STATUS_GOOD:
            return
        for idx in range(1, num_opts.value):
            desc_p = self.lib.sane_get_option_descriptor(self.handle, idx)
            if desc_p and desc_p.contents.name:
                self.options[desc_p.contents.name.decode("utf-8", errors="ignore")] = (idx, desc_p.contents.type, desc_p.contents.size)

    def _set_opt(self, name, value):
        if name not in self.options:
            return
        idx, otype, osize = self.options[name]
        info = ctypes.c_int(0)
        if otype == SANE_TYPE_INT:
            buf = ctypes.c_int(int(value))
            ptr = ctypes.byref(buf)
        elif otype == SANE_TYPE_FIXED:
            buf = ctypes.c_int(int(round(float(value) * 65536)))
            ptr = ctypes.byref(buf)
        elif otype == SANE_TYPE_STRING:
            raw = str(value).encode("utf-8")
            buf = ctypes.create_string_buffer(raw, max(osize, len(raw) + 1))
            ptr = buf
        else:
            return
        self.lib.sane_control_option(self.handle, idx, SANE_ACTION_SET_VALUE, ptr, ctypes.byref(info))

    def acquire_raw(self, dpi=150, mode="Gray", area=(0, 0, 210, 290), on_phase=None, on_progress=None):
        was_warm = self.is_open
        if on_phase:
            on_phase("Connessione USB scanner...")
        self.open()
        self._set_opt("resolution", dpi)
        if mode in ("Color", "Gray", "Lineart"):
            self._set_opt("mode", mode)
        tl_x, tl_y, br_x, br_y = area
        self._set_opt("tl-x", tl_x)
        self._set_opt("tl-y", tl_y)
        self._set_opt("br-x", br_x)
        self._set_opt("br-y", br_y)

        apply_niash_env()
        os.environ["NIASH_COLD_SCAN"] = "0" if was_warm else "1"

        if on_phase:
            if was_warm:
                on_phase("Calibrazione rapida (a caldo)...")
            elif SETTINGS.get("niash_fast_warmup") and STATE.patch_info.get("installed"):
                on_phase(f"Fast Warmup lampada ({SETTINGS.get('niash_warmup_sec')}s)...")
            else:
                on_phase("Riscaldamento & calibrazione lampada CCFL...")

        st = self.lib.sane_start(self.handle)
        if st != SANE_STATUS_GOOD:
            raise RuntimeError(f"sane_start fallita: {self._err(st)}")

        params = SANE_Parameters()
        st = self.lib.sane_get_parameters(self.handle, ctypes.byref(params))
        if st != SANE_STATUS_GOOD:
            self.lib.sane_cancel(self.handle)
            raise RuntimeError(f"sane_get_parameters fallita: {self._err(st)}")

        if on_phase:
            on_phase(f"Scansione in corso ({dpi} DPI {mode})...")

        total_expected = max(1, params.bytes_per_line * params.lines) if params.lines > 0 else 0
        read_bytes = 0
        buf = (ctypes.c_ubyte * 65536)()
        length = ctypes.c_int(0)
        chunks = []
        try:
            while True:
                st = self.lib.sane_read(self.handle, buf, 65536, ctypes.byref(length))
                if st == SANE_STATUS_EOF:
                    break
                if st != SANE_STATUS_GOOD:
                    raise RuntimeError(f"sane_read fallita: {self._err(st)}")
                if length.value > 0:
                    chunks.append(ctypes.string_at(buf, length.value))
                    read_bytes += length.value
                    if on_progress and total_expected > 0:
                        on_progress(min(99, int(read_bytes * 100 / total_expected)))
        except Exception:
            self.lib.sane_cancel(self.handle)
            raise

        if on_progress:
            on_progress(100)
        self.last_used = time.monotonic()
        return params, b"".join(chunks), was_warm

    def close(self, exit_sane=False):
        if self.handle is not None and self.lib is not None:
            try:
                self.lib.sane_cancel(self.handle)
            except Exception:
                pass
            try:
                self.lib.sane_close(self.handle)
            except Exception:
                pass
            self.handle = None
            self.options = {}
            self.warmed_since = 0.0
        if exit_sane and self.inited and self.lib is not None:
            try:
                self.lib.sane_exit()
            except Exception:
                pass
            self.inited = False
            self.dev_name = None


SCANNER = PersistentSaneScanner()
QUEUE_WAKE = threading.Event()
QUEUE_LOCK = threading.Lock()


class ScannerState:
    def __init__(self):
        self.lock = threading.Lock()
        self.busy = False
        self.status = "Pronto"
        self.phase = "In attesa"
        self.progress = 0
        self.job_started_at = 0.0
        self.last_error = ""
        self.batch_pages = []
        self.page_versions = {}
        self.pdfs = []
        self.logs = deque(maxlen=80)
        self.gpio_backend = "non inizializzato"
        self.last_button = None
        self.last_preview_ts = 0
        self.patch_info = detect_niash_patch()
        self.saned_active = check_saned_status()
        self.stats = load_stats()
        self._reload_existing()

    def _reload_existing(self):
        self.batch_pages = sorted(p.name for p in BATCH_DIR.glob("*.jpg"))
        for n in self.batch_pages:
            self.page_versions[n] = 1
        for p in sorted(PDF_DIR.glob("*.pdf"), key=lambda x: x.stat().st_mtime, reverse=True):
            self.pdfs.append({
                "name": p.name,
                "pages": "?",
                "kb": max(1, p.stat().st_size // 1024),
                "uploaded": False,
                "queued": (QUEUE_DIR / p.name).exists(),
                "ts": datetime.fromtimestamp(p.stat().st_mtime).strftime("%H:%M:%S"),
                "title": p.stem,
            })

    def log(self, msg, level="info"):
        ts = datetime.now().strftime("%H:%M:%S")
        self.logs.appendleft({"ts": ts, "level": level, "msg": msg})
        print(f"[{ts}] {msg}", flush=True)

    def record_scan(self, duration, kb, dpi, mode, was_warm):
        self.stats["total_pages"] += 1
        self.stats["session_pages"] += 1
        mc = self.stats.setdefault("mode_counts", {"Gray": 0, "Color": 0, "Lineart": 0})
        mc[mode] = mc.get(mode, 0) + 1
        bucket = "warm_times" if was_warm else "cold_times"
        arr = self.stats[bucket]
        arr.append(round(duration, 1))
        if len(arr) > 25:
            del arr[:-25]
        rec = {
            "ts": datetime.now().strftime("%H:%M"),
            "sec": round(duration, 1),
            "kb": kb,
            "dpi": dpi,
            "mode": mode,
            "warm": was_warm,
            "fast": bool(SETTINGS.get("niash_fast_warmup") and self.patch_info.get("installed")),
        }
        self.stats["recent_scans"].append(rec)
        if len(self.stats["recent_scans"]) > 12:
            del self.stats["recent_scans"][:-12]
        try:
            save_json_atomic(STATS_FILE, self.stats)
        except Exception:
            pass

    def record_upload(self):
        self.stats["total_uploads"] += 1
        try:
            save_json_atomic(STATS_FILE, self.stats)
        except Exception:
            pass

    def list_queue(self):
        items = []
        for jf in sorted(QUEUE_DIR.glob("*.json")):
            try:
                meta = json.loads(jf.read_text(encoding="utf-8"))
                pdf_f = QUEUE_DIR / meta["name"]
                if pdf_f.exists():
                    meta["kb"] = max(1, pdf_f.stat().st_size // 1024)
                    items.append(meta)
                else:
                    jf.unlink(missing_ok=True)
            except Exception:
                pass
        return items

    def snapshot(self):
        timeout = int(SETTINGS.get("lamp_idle_timeout", 600))
        auto_sb = bool(SETTINGS.get("lamp_auto_standby", True))
        idle_left = 0
        if SCANNER.is_open and auto_sb and timeout > 0:
            idle_left = max(0, int(timeout - (time.monotonic() - SCANNER.last_used)))
        elapsed = round(time.monotonic() - self.job_started_at, 1) if self.busy and self.job_started_at else 0.0
        cold_list = self.stats.get("cold_times", [])
        warm_list = self.stats.get("warm_times", [])

        return {
            "busy": self.busy,
            "status": "Scanner di Rete" if self.saned_active else self.status,
            "phase": "USB condivisa via saned (rete)" if self.saned_active else self.phase,
            "progress": self.progress,
            "elapsed": elapsed,
            "last_error": self.last_error,
            "device": SCANNER.dev_name or ("saned attivo" if self.saned_active else "standby"),
            "lamp_warm": SCANNER.is_open,
            "idle_left": idle_left,
            "idle_total": timeout if auto_sb else 0,
            "saned_active": self.saned_active,
            "gpio": self.gpio_backend,
            "last_button": self.last_button,
            "has_preview": LAST_PREVIEW.exists(),
            "preview_ts": self.last_preview_ts,
            "patch": self.patch_info,
            "paperless_configured": bool(PAPERLESS_URL and PAPERLESS_TOKEN),
            "paperless_url": PAPERLESS_URL,
            "settings": SETTINGS,
            "stats": {
                "total_pages": self.stats.get("total_pages", 0),
                "session_pages": self.stats.get("session_pages", 0),
                "total_uploads": self.stats.get("total_uploads", 0),
                "avg_cold": round(sum(cold_list) / len(cold_list), 1) if cold_list else None,
                "avg_warm": round(sum(warm_list) / len(warm_list), 1) if warm_list else None,
                "mode_counts": self.stats.get("mode_counts", {"Gray": 0, "Color": 0, "Lineart": 0}),
                "recent_scans": self.stats.get("recent_scans", []),
            },
            "telemetry": TELEMETRY.sample(),
            "wifi_ssid": _get_wifi_ssid_cached(),
            "skew_deg": float(SETTINGS.get("skew_deg", 0.0) or 0.0),
            "batch": [{"name": n, "v": self.page_versions.get(n, 1)} for n in self.batch_pages],
            "pdfs": list(self.pdfs),
            "queue": self.list_queue(),
            "logs": list(self.logs),
        }


STATE = ScannerState()


def resolve_area(preset=None, custom_w=None, custom_h=None):
    p = preset or SETTINGS.get("paper_preset", "A4")
    if p == "Custom":
        w = max(20, min(220, int(custom_w or SETTINGS.get("custom_w", 210))))
        h = max(20, min(297, int(custom_h or SETTINGS.get("custom_h", 290))))
        return (0, 0, w, h)
    return PAPER_PRESETS.get(p, PAPER_PRESETS["A4"])


def save_raw_to_jpeg(params, raw_bytes, out_path, quality=85, auto_contrast=False):
    from PIL import Image, ImageOps

    w = params.pixels_per_line
    bpl = params.bytes_per_line
    h = params.lines if params.lines > 0 else (len(raw_bytes) // bpl)

    if params.format == SANE_FRAME_RGB:
        expected, magic, maxval = w * 3, "P6\n", "255\n"
    elif params.format == SANE_FRAME_GRAY and params.depth == 8:
        expected, magic, maxval = w, "P5\n", "255\n"
    elif params.format == SANE_FRAME_GRAY and params.depth == 1:
        expected, magic, maxval = (w + 7) // 8, "P4\n", ""
    else:
        raise RuntimeError(f"Formato SANE non supportato (format={params.format}, depth={params.depth})")

    if bpl > expected:
        raw_bytes = b"".join(raw_bytes[i * bpl : i * bpl + expected] for i in range(h))

    header = f"{magic}{w} {h}\n{maxval}".encode("ascii")
    img = Image.open(io.BytesIO(header + raw_bytes))
    img = _apply_skew_correction(img)
    if img.mode == "1":
        img = img.convert("L")
    if auto_contrast and img.mode in ("L", "RGB"):
        img = ImageOps.autocontrast(img, cutoff=1)

    img.save(out_path, format="JPEG", quality=max(50, min(98, int(quality))))

    prev = img.copy()
    prev.thumbnail((540, 760))
    prev.save(LAST_PREVIEW, format="JPEG", quality=76)
    STATE.last_preview_ts = int(time.time())


def run_scan_to_jpg(dpi=None, mode=None, area=None, quality=None, auto_contrast=None):
    if STATE.saned_active:
        raise RuntimeError("Modalità Scanner di Rete (saned) attiva: disattivala prima di scansionare")

    dpi = int(dpi or SETTINGS["default_dpi"])
    mode = mode or SETTINGS["default_mode"]
    area = area or resolve_area()
    quality = int(quality or SETTINGS["jpeg_quality"])
    auto_contrast = SETTINGS["auto_contrast"] if auto_contrast is None else bool(auto_contrast)

    out_name = f"p_{datetime.now().strftime('%H%M%S_%f')[:10]}.jpg"
    out_path = BATCH_DIR / out_name

    t0 = time.monotonic()
    try:
        params, raw, was_warm = SCANNER.acquire_raw(
            dpi=dpi, mode=mode, area=area,
            on_phase=lambda txt: setattr(STATE, "phase", "Preriscaldamento lampada CCFL..." if str(txt).startswith("Scansione") else txt),
            on_progress=lambda pct: setattr(STATE, "progress", pct),
        )
    except Exception as e:
        STATE.log(f"Riavvio connessione USB ({e})...", "warn")
        SCANNER.open(force_reinit=True)
        params, raw, was_warm = SCANNER.acquire_raw(
            dpi=dpi, mode=mode, area=area,
            on_phase=lambda txt: setattr(STATE, "phase", "Preriscaldamento lampada CCFL..." if str(txt).startswith("Scansione") else txt),
            on_progress=lambda pct: setattr(STATE, "progress", pct),
        )

    STATE.phase = "Compressione JPEG & anteprima..."
    save_raw_to_jpeg(params, raw, out_path, quality=quality, auto_contrast=auto_contrast)
    dt = time.monotonic() - t0
    kb = max(1, out_path.stat().st_size // 1024)
    STATE.record_scan(dt, kb, dpi, mode, was_warm)
    STATE.log(f"Acquisita {'a caldo' if was_warm else 'a freddo'} ({dpi} DPI {mode}, {kb} KB in {dt:.1f}s)", "ok")
    return out_path


def build_pdf(image_paths, title=""):
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    prefix = SETTINGS.get("title_prefix", "").strip()
    full_title = f"{prefix} {title}".strip() if (prefix and title) else (title.strip() or prefix)
    safe_title = "".join(c for c in full_title if c.isalnum() or c in ("-", "_", " ")).strip().replace(" ", "_")
    pdf_name = f"{safe_title}_{ts}.pdf" if safe_title else f"scan_{ts}.pdf"
    pdf_path = PDF_DIR / pdf_name

    STATE.phase = f"Generazione PDF ({len(image_paths)} pag.)..."
    cmd = ["img2pdf", "--pagesize", "A4", "-o", str(pdf_path)] + [str(p) for p in image_paths]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if res.returncode != 0 or not pdf_path.exists():
        raise RuntimeError(f"Errore img2pdf: {(res.stderr or res.stdout).strip()}")

    while len(STATE.pdfs) >= MAX_STORED_PDFS:
        old = STATE.pdfs.pop()
        (PDF_DIR / old["name"]).unlink(missing_ok=True)

    meta = {
        "name": pdf_name,
        "pages": len(image_paths),
        "kb": max(1, pdf_path.stat().st_size // 1024),
        "uploaded": False,
        "queued": False,
        "ts": datetime.now().strftime("%H:%M:%S"),
        "title": full_title or f"Scansione {ts}",
    }
    STATE.pdfs.insert(0, meta)
    return pdf_path, meta


def upload_to_paperless(pdf_path, title=""):
    if not PAPERLESS_URL or not PAPERLESS_TOKEN:
        raise RuntimeError("PAPERLESS_URL o PAPERLESS_TOKEN mancanti in config.env")

    boundary = f"----ScanBox{uuid.uuid4().hex}"
    parts = []
    if title.strip():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="title"\r\n\r\n'
            f"{title.strip()}\r\n".encode("utf-8")
        )

    pdf_bytes = pdf_path.read_bytes()
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="document"; filename="{pdf_path.name}"\r\n'
        f"Content-Type: application/pdf\r\n\r\n".encode("utf-8")
        + pdf_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    req = urllib.request.Request(
        f"{PAPERLESS_URL}/api/documents/post_document/",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Token {PAPERLESS_TOKEN}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            resp.read()
            if resp.status not in (200, 201, 202):
                raise RuntimeError(f"HTTP {resp.status}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="ignore")[:180]
        raise RuntimeError(f"Paperless HTTP {e.code}: {detail}") from e
    except Exception as e:
        raise RuntimeError(f"Invio Paperless fallito: {e}") from e


def enqueue_persistent(pdf_path, title, err_msg):
    with QUEUE_LOCK:
        dst = QUEUE_DIR / pdf_path.name
        shutil.copy2(pdf_path, dst)
        meta = {
            "name": pdf_path.name,
            "title": title,
            "created_at": datetime.now().strftime("%d/%m %H:%M:%S"),
            "attempts": 1,
            "last_error": str(err_msg)[:160],
        }
        save_json_atomic(QUEUE_DIR / f"{pdf_path.name}.json", meta)
    STATE.log(f"Salvato in coda persistente su SD: {pdf_path.name} (verrà reinviato e poi eliminato)", "warn")


def upload_or_enqueue(pdf_path, meta):
    STATE.phase = "Invio a Paperless-ngx..."
    try:
        upload_to_paperless(pdf_path, title=meta["title"])
        meta["uploaded"] = True
        meta["queued"] = False
        STATE.record_upload()
        BUZZER.beep("ok")
        STATE.log(f"Inviato a Paperless: {pdf_path.name}", "ok")
    except Exception as e:
        enqueue_persistent(pdf_path, meta["title"], str(e))
        meta["queued"] = True
        BUZZER.beep("err")


def process_queue_once(only_name=None):
    if not PAPERLESS_URL or not PAPERLESS_TOKEN:
        return 0
    sent = 0
    with QUEUE_LOCK:
        files = sorted(QUEUE_DIR.glob("*.json"))
    for jf in files:
        try:
            meta = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            continue
        name = meta.get("name", "")
        if only_name and name != only_name:
            continue
        pdf_p = QUEUE_DIR / name
        if not pdf_p.exists():
            jf.unlink(missing_ok=True)
            continue
        try:
            upload_to_paperless(pdf_p, title=meta.get("title", ""))
            with QUEUE_LOCK:
                pdf_p.unlink(missing_ok=True)
                jf.unlink(missing_ok=True)
            for m in STATE.pdfs:
                if m["name"] == name:
                    m["uploaded"] = True
                    m["queued"] = False
            STATE.record_upload()
            sent += 1
            BUZZER.beep("ok")
            STATE.log(f"Coda persistente: {name} inviato a Paperless ed eliminato dal Pi", "ok")
        except Exception as e:
            meta["attempts"] = int(meta.get("attempts", 0)) + 1
            meta["last_error"] = str(e)[:160]
            try:
                save_json_atomic(jf, meta)
            except Exception:
                pass
    return sent


def start_queue_worker():
    def _loop():
        time.sleep(10)  # Attende Wi-Fi al boot
        while True:
            try:
                if list(QUEUE_DIR.glob("*.json")):
                    process_queue_once()
            except Exception as e:
                STATE.log(f"Errore worker coda: {e}", "warn")
            wait_s = max(15, int(SETTINGS.get("queue_retry_sec", 60)))
            QUEUE_WAKE.wait(timeout=wait_s)
            QUEUE_WAKE.clear()

    threading.Thread(target=_loop, daemon=True).start()


def toggle_saned_mode(enable):
    if not STATE.lock.acquire(blocking=False):
        return False, "Scanner occupato: attendi la fine dell'operazione"
    try:
        if enable:
            SCANNER.close(exit_sane=True)
            r = subprocess.run(["systemctl", "start", "saned.socket"], capture_output=True, text=True, timeout=15)
            if r.returncode != 0:
                err = (r.stderr or r.stdout or "saned.socket non trovato").strip()
                STATE.log(f"Errore avvio saned: {err}", "err")
                return False, err
            STATE.saned_active = True
            STATE.log("Modalità Scanner di Rete (saned) ATTIVA: USB liberata per la rete", "ok")
        else:
            subprocess.run(["systemctl", "stop", "saned.socket"], capture_output=True, text=True, timeout=15)
            subprocess.run(["systemctl", "stop", "saned@*.service"], capture_output=True, text=True, timeout=10)
            STATE.saned_active = False
            STATE.log("Modalità Scanner di Rete (saned) DISATTIVATA: controllo tornato a ScanBox")
        return True, "ok"
    finally:
        STATE.lock.release()


def trigger_system_power(action):
    BUZZER.beep("power")
    SCANNER.close(exit_sane=True)
    STATE.log(f"Richiesto {action} sicuro del Raspberry Pi...", "warn")

    def _delayed():
        time.sleep(1.4)
        cmd = ["systemctl", "reboot"] if action == "reboot" else ["systemctl", "poweroff"]
        subprocess.run(cmd, check=False)

    threading.Thread(target=_delayed, daemon=True).start()


def start_job(fn, *args, **kwargs):
    if not STATE.lock.acquire(blocking=False):
        STATE.log("Scanner occupato: comando ignorato", "warn")
        return False

    def _runner():
        STATE.busy = True
        STATE.last_error = ""
        STATE.progress = 0
        STATE.job_started_at = time.monotonic()
        try:
            fn(*args, **kwargs)
        except Exception as e:
            STATE.last_error = str(e)
            STATE.status = "Errore"
            STATE.phase = "Operazione fallita"
            BUZZER.beep("err")
            STATE.log(f"ERRORE: {e}", "err")
        finally:
            if SCANNER.is_open:
                SCANNER.last_used = time.monotonic()
            STATE.busy = False
            STATE.job_started_at = 0.0
            if STATE.status != "Errore":
                STATE.status = "Pronto"
                STATE.phase = "In attesa"
            STATE.lock.release()

    threading.Thread(target=_runner, daemon=True).start()
    return True


def job_warmup():
    if STATE.saned_active:
        raise RuntimeError("Disattiva prima Modalità Scanner di Rete (saned)")
    STATE.status = "Preriscaldamento"
    STATE.log("Avvio preriscaldamento lampada CCFL...")
    t0 = time.monotonic()
    SCANNER.acquire_raw(
        dpi=75, mode="Gray", area=(0, 0, 10, 10),
        on_phase=lambda txt: setattr(STATE, "phase", txt),
    )
    BUZZER.beep("ok")
    STATE.log(f"Lampada calda e pronta ({time.monotonic() - t0:.1f}s)", "ok")


def job_standby():
    if SCANNER.is_open:
        SCANNER.close()
        STATE.log("Lampada spenta (standby)")


def job_single(dpi=None, mode=None, area=None, quality=None, auto_contrast=None, title="", upload=True, source="Web"):
    STATE.status = "Scansione"
    STATE.log(f"[{source}] Scansione singola ({dpi or SETTINGS['default_dpi']} DPI, {mode or SETTINGS['default_mode']})")
    img_path = run_scan_to_jpg(dpi=dpi, mode=mode, area=area, quality=quality, auto_contrast=auto_contrast)
    try:
        pdf_path, meta = build_pdf([img_path], title=title)
    finally:
        img_path.unlink(missing_ok=True)

    if upload:
        upload_or_enqueue(pdf_path, meta)
    else:
        BUZZER.beep("ok")
        STATE.log(f"PDF pronto per download: {pdf_path.name}", "ok")


def job_add_page(dpi=None, mode=None, area=None, quality=None, auto_contrast=None, source="Web"):
    STATE.status = "Fascicolo"
    STATE.log(f"[{source}] Pagina {len(STATE.batch_pages) + 1} nel fascicolo ({dpi or SETTINGS['default_dpi']} DPI, {mode or SETTINGS['default_mode']})")
    img_path = run_scan_to_jpg(dpi=dpi, mode=mode, area=area, quality=quality, auto_contrast=auto_contrast)
    STATE.batch_pages.append(img_path.name)
    STATE.page_versions[img_path.name] = 1
    BUZZER.beep("ok")
    STATE.log(f"Fascicolo: {len(STATE.batch_pages)} pagina/e in coda", "ok")


def job_finish_batch(title="", upload=True, source="Web"):
    if not STATE.batch_pages:
        raise RuntimeError("Nessuna pagina nel fascicolo")
    paths = [BATCH_DIR / name for name in STATE.batch_pages if (BATCH_DIR / name).exists()]
    if not paths:
        STATE.batch_pages.clear()
        raise RuntimeError("Pagine temporanee non trovate")

    STATE.status = "Chiusura PDF"
    pdf_path, meta = build_pdf(paths, title=title)
    for p in paths:
        p.unlink(missing_ok=True)
        STATE.page_versions.pop(p.name, None)
    STATE.batch_pages.clear()

    if upload:
        upload_or_enqueue(pdf_path, meta)
    else:
        BUZZER.beep("ok")
        STATE.log(f"[{source}] Fascicolo PDF pronto: {pdf_path.name}", "ok")


def job_retry_ram_pdf(pdf_name):
    safe = os.path.basename(pdf_name)
    pdf_path = PDF_DIR / safe
    if not pdf_path.exists():
        raise RuntimeError("File PDF non più presente in RAM")
    meta = next((m for m in STATE.pdfs if m["name"] == safe), {"title": pdf_path.stem, "name": safe})
    STATE.status = "Invio Paperless"
    upload_or_enqueue(pdf_path, meta)


IDENTIFY_STATE = {"active": False, "last": None, "seq": 0}


def execute_trigger(pin, press_kind, source_prefix="GPIO"):
    if IDENTIFY_STATE["active"] and source_prefix == "GPIO":
        IDENTIFY_STATE["seq"] += 1
        IDENTIFY_STATE["last"] = {
            "pin": int(pin),
            "kind": press_kind,
            "ts": datetime.now().strftime("%H:%M:%S"),
            "seq": IDENTIFY_STATE["seq"],
        }
        BUZZER.beep("long" if press_kind == "long" else "click")
        STATE.log(f"[IDENTIFICA] GPIO {pin} ({'Pressione lunga' if press_kind == 'long' else 'Click breve'})")
        return

    cfg = SETTINGS.get("btn_config", {}).get(str(pin), {}).get(press_kind)
    if not isinstance(cfg, dict):
        return
    action = cfg.get("action", "disabled")
    if action == "disabled":
        return

    STATE.last_button = {"pin": int(pin), "kind": press_kind, "action": action, "ts": datetime.now().strftime("%H:%M:%S")}
    _snd = cfg.get("sound", "default")
    if _snd != "none":
        BUZZER.beep(("long" if press_kind == "long" else "click") if _snd == "default" else _snd)

    dpi = int(cfg.get("dpi", SETTINGS["default_dpi"]))
    mode = cfg.get("mode", SETTINGS["default_mode"])
    area = resolve_area(cfg.get("paper", SETTINGS["paper_preset"]))
    upload = bool(cfg.get("upload", True)) and bool(SETTINGS.get("paperless_auto_upload", True))
    src = f"{source_prefix} {pin} ({'Lungo' if press_kind == 'long' else 'Breve'})"

    if action == "single_scan":
        start_job(job_single, dpi=dpi, mode=mode, area=area, upload=upload, source=src)
    elif action == "add_page":
        start_job(job_add_page, dpi=dpi, mode=mode, area=area, source=src)
    elif action == "finish_batch":
        if STATE.batch_pages:
            start_job(job_finish_batch, upload=upload, source=src)
        else:
            start_job(job_single, dpi=dpi, mode=mode, area=area, upload=upload, source=src)
    elif action == "clear_batch":
        if not STATE.busy:
            for n in STATE.batch_pages:
                (BATCH_DIR / n).unlink(missing_ok=True)
            STATE.batch_pages.clear()
            STATE.page_versions.clear()
            STATE.log(f"[{src}] Fascicolo svuotato")
    elif action == "warmup_toggle":
        start_job(job_standby if SCANNER.is_open else job_warmup)
    elif action == "saned_toggle":
        toggle_saned_mode(not STATE.saned_active)
    elif action == "shutdown_pi":
        trigger_system_power("shutdown")


def start_idle_watcher():
    def _loop():
        while True:
            time.sleep(5)
            auto_sb = bool(SETTINGS.get("lamp_auto_standby", True))
            timeout = int(SETTINGS.get("lamp_idle_timeout", 600))
            if auto_sb and timeout > 0 and SCANNER.is_open and not STATE.busy:
                if (time.monotonic() - SCANNER.last_used) >= timeout:
                    if STATE.lock.acquire(blocking=False):
                        try:
                            if SCANNER.is_open and (time.monotonic() - SCANNER.last_used) >= timeout:
                                SCANNER.close()
                                STATE.log(f"Standby automatico dopo {timeout // 60} min (lampada spenta)")
                        finally:
                            STATE.lock.release()

    threading.Thread(target=_loop, daemon=True).start()


def start_gpio_watcher():
    pins = [27, 22, 17]
    chip_path = _detect_gpio_chip()
    if not chip_path:
        STATE.gpio_backend = "non presente (Linux PC)"
        STATE.log("Nessun controller GPIO rilevato: pulsanti fisici disattivati (modalità Linux generico)")
        return
    read_states = None
    try:
        import gpiod
        if hasattr(gpiod, "request_lines"):
            req = gpiod.request_lines(
                chip_path,
                consumer="scanbox",
                config={
                    p: gpiod.LineSettings(direction=gpiod.line.Direction.INPUT, bias=gpiod.line.Bias.PULL_UP)
                    for p in pins
                },
            )
            read_states = lambda: {p: (req.get_value(p) == gpiod.line.Value.INACTIVE) for p in pins}
            STATE.gpio_backend = "libgpiod v2"
        else:
            chip = gpiod.Chip("gpiochip0")
            lines = chip.get_lines(pins)
            flags = getattr(gpiod, "LINE_REQ_FLAG_BIAS_PULL_UP", 0)
            lines.request(consumer="scanbox", type=gpiod.LINE_REQ_DIR_IN, flags=flags)
            read_states = lambda: {p: (v == 0) for p, v in zip(pins, lines.get_values())}
            STATE.gpio_backend = "libgpiod v1"
    except Exception as e_gpiod:
        try:
            import RPi.GPIO as GPIO
            GPIO.setwarnings(False)
            GPIO.setmode(GPIO.BCM)
            for p in pins:
                GPIO.setup(p, GPIO.IN, pull_up_down=GPIO.PUD_UP)
            read_states = lambda: {p: (GPIO.input(p) == 0) for p in pins}
            STATE.gpio_backend = "RPi.GPIO"
        except Exception as e_rpi:
            STATE.gpio_backend = "disattivo (gpiod non installato)"
            STATE.log(f"GPIO non attivi: {STATE.gpio_backend}", "warn")
            return

    STATE.log(f"GPIO attivi ({STATE.gpio_backend}) sui pin {pins} (breve + lungo)")

    def _loop():
        down_since = {p: None for p in pins}
        up_since = {p: None for p in pins}
        long_fired = {p: False for p in pins}
        cooldown_until = {p: 0.0 for p in pins}
        release_debounce_s = 0.15

        while True:
            try:
                now = time.monotonic()
                long_s = max(0.6, min(4.0, int(SETTINGS.get("long_press_ms", 1400)) / 1000.0))
                states = read_states()
                for p, is_down in states.items():
                    if is_down:
                        if down_since[p] is None:
                            if now < cooldown_until[p]:
                                continue
                            down_since[p] = now
                            up_since[p] = None
                            long_fired[p] = False
                        else:
                            up_since[p] = None
                            if not long_fired[p] and (now - down_since[p]) >= long_s:
                                long_fired[p] = True
                                execute_trigger(p, "long", "GPIO")
                    else:
                        if down_since[p] is not None:
                            if up_since[p] is None:
                                up_since[p] = now
                            elif (now - up_since[p]) >= release_debounce_s:
                                held = up_since[p] - down_since[p]
                                was_long = long_fired[p]
                                down_since[p] = None
                                up_since[p] = None
                                long_fired[p] = False
                                if was_long:
                                    cooldown_until[p] = now + 0.5
                                elif held >= 0.05:
                                    cooldown_until[p] = now + 0.35
                                    execute_trigger(p, "short", "GPIO")
            except Exception as e:
                STATE.log(f"Errore lettura GPIO: {e}", "err")
                time.sleep(1.0)
            time.sleep(0.02)

    threading.Thread(target=_loop, daemon=True).start()


HTML_PAGE = r"""<!doctype html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>HP ScanJet 3400c · Paperless Console</title>
<style>
  /* === BASE & PAPERLESS (DARK) === */
  :root{
    --bg:#0b0f0d;--panel:#111714;--panel-glass:rgba(15,21,18,.84);
    --card:#151d19;--card2:#1b2520;--input-bg:#0e1411;
    --bd:rgba(255,255,255,.07);--bd2:rgba(255,255,255,.14);
    --fg:#edf4ef;--muted:#889c91;--dim:#5d7066;
    --p:#22c55e;--p-dark:#15803d;--p-glow:rgba(34,197,94,.22);--bg-glow:rgba(21,128,61,.16);
    --amber:#f59e0b;--cyan:#14b8a6;--err:#ef4444;
    --tag-ok-bg:rgba(34,197,94,.14);--tag-ok-fg:#86efac;--tag-ok-bd:rgba(34,197,94,.32);
    --tag-warn-bg:rgba(245,158,11,.15);--tag-warn-fg:#fcd34d;--tag-warn-bd:rgba(245,158,11,.35);
    --tag-err-bg:rgba(239,68,68,.15);--tag-err-fg:#fca5a5;--tag-err-bd:rgba(239,68,68,.35);
    --tag-cyan-bg:rgba(20,184,166,.15);--tag-cyan-fg:#5eead4;--tag-cyan-bd:rgba(20,184,166,.35);
    --r:16px;--r-sm:11px;
    --font:-apple-system,BlinkMacSystemFont,"SF Pro Display",Inter,"Segoe UI",Roboto,sans-serif;
    --ease-mac:cubic-bezier(0.22, 1, 0.36, 1);
    --ease-spring:cubic-bezier(0.34, 1.45, 0.64, 1);
    color-scheme:dark;
  }

  *{box-sizing:border-box}
  html,body{margin:0;padding:0;max-width:100%;overflow-x:clip;}
  body{
    font-family:var(--font);color:var(--fg);min-height:100vh;
    display:flex;flex-direction:column;
    background:radial-gradient(900px 520px at 85% -12%,var(--bg-glow),transparent 62%),var(--bg);
    -webkit-font-smoothing:antialiased;
    transition:background .38s var(--ease-mac), color .3s var(--ease-mac);
  }
  html.ui-morphing *, html.ui-morphing *::before, html.ui-morphing *::after{
    transition:background-color .34s var(--ease-mac), border-color .34s var(--ease-mac), color .28s var(--ease-mac), box-shadow .34s var(--ease-mac)!important;
  }

  /* === UNICA TOPBAR STICKY === */
  .sidebar{
    position:sticky;top:0;z-index:100;width:100%;
    background:var(--panel-glass);border-bottom:1px solid var(--bd);
    backdrop-filter:blur(22px) saturate(170%);-webkit-backdrop-filter:blur(22px) saturate(170%);
    padding:10px 22px;display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap;
  }
  .topbar-left{display:flex;align-items:center;gap:12px;min-width:0;}
  .brand{display:flex;align-items:center;gap:10px;padding:0;flex-shrink:0;}
  .logo{
    width:36px;height:36px;border-radius:11px;display:grid;place-items:center;flex-shrink:0;
    background:linear-gradient(135deg,var(--p),var(--p-dark));box-shadow:0 6px 16px var(--p-glow);
    color:#fff;transition:transform .32s var(--ease-spring);
  }
  .logo:hover{transform:scale(1.06);}
  .brand-name{font-weight:800;font-size:1.02rem;letter-spacing:-.02em;line-height:1.1;}
  .brand-sub{font-size:.69rem;color:var(--muted);line-height:1.2;}

  .dev-box{
    background:var(--card);border:1px solid var(--bd);border-radius:999px;
    padding:5px 12px;display:flex;align-items:center;gap:9px;flex-shrink:0;
  }
  .dev-box .t{font-size:.76rem;font-weight:700;line-height:1.1;}
  .dev-box .s{font-size:.66rem;color:var(--muted);max-width:165px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
  .dot{width:8px;height:8px;border-radius:50%;background:var(--dim);flex-shrink:0;}
  .dot.ok{background:var(--p);box-shadow:0 0 8px var(--p);}
  .dot.busy{background:var(--amber);box-shadow:0 0 8px var(--amber);animation:pulse 1s infinite;}
  .dot.err{background:var(--err);box-shadow:0 0 8px var(--err);}
  .dot.cyan{background:var(--cyan);box-shadow:0 0 8px var(--cyan);}
  @keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}

  /* Navigazione centrale a pillole + animazione voci avanzate */
  .nav{
    display:flex;align-items:center;justify-content:center;gap:4px;
    flex:1 1 auto;min-width:0;
  }
  .nav-btn{
    display:inline-flex;align-items:center;justify-content:center;gap:8px;
    padding:8px 14px;border-radius:999px;border:1px solid transparent;background:transparent;
    color:var(--muted);font-size:.84rem;font-weight:600;cursor:pointer;white-space:nowrap;flex-shrink:0;
    max-width:240px;overflow:hidden;opacity:1;transform:scale(1);
    transition:
      max-width .38s var(--ease-mac),
      padding .38s var(--ease-mac),
      margin .38s var(--ease-mac),
      opacity .26s var(--ease-mac),
      transform .3s var(--ease-spring),
      background .24s var(--ease-mac),
      box-shadow .24s var(--ease-mac),
      color .2s;
  }
  .nav-btn:hover{background:var(--card2);color:var(--fg);transform:translateY(-1px);}
  .nav-btn:active{transform:scale(.95);}
  .nav-btn.active{background:var(--card2);border-color:var(--bd2);color:var(--fg);}
  .nav-btn.active svg{color:var(--p);}
  .nav-left{display:inline-flex;align-items:center;gap:7px;}
  .nav-badge{font-size:.69rem;padding:2px 7px;border-radius:99px;background:var(--card2);color:var(--fg);font-weight:700;}
  .nav-badge.warn{background:var(--tag-warn-bg);color:var(--tag-warn-fg);border:1px solid var(--tag-warn-bd);}
  .nav-badge.ok{background:var(--tag-ok-bg);color:var(--tag-ok-fg);border:1px solid var(--tag-ok-bd);}

  html[data-ui-mode="simple"] .nav-btn.nav-adv{
    max-width:0!important;padding-left:0!important;padding-right:0!important;
    margin-left:-4px!important;border-width:0!important;opacity:0!important;
    transform:scale(.85)!important;pointer-events:none!important;
  }

  /* Controlli destra Topbar */
  .topbar-right{display:flex;align-items:center;gap:10px;flex-shrink:0;}

  /* Segmented control scorrevole stile macOS */
  .mode-toggle{
    position:relative;display:grid;grid-template-columns:1fr 1fr;padding:3px;border-radius:999px;
    background:var(--card);border:1px solid var(--bd);min-width:166px;isolation:isolate;
  }
  .mode-thumb{
    position:absolute;top:3px;bottom:3px;left:3px;width:calc(50% - 3px);border-radius:999px;
    background:var(--p);box-shadow:0 3px 10px var(--p-glow);z-index:0;pointer-events:none;
    transform:translateX(0);transition:transform .38s var(--ease-spring), background .3s var(--ease-mac);
  }
  html[data-ui-mode="advanced"] .mode-thumb{transform:translateX(100%);}
  .mode-toggle button{
    position:relative;z-index:1;border:0!important;background:transparent!important;box-shadow:none!important;
    color:var(--muted);padding:6px 12px;border-radius:999px;font-size:.76rem;font-weight:700;cursor:pointer;
    transition:color .28s var(--ease-mac);
  }
  .mode-toggle button:hover,.mode-toggle button:active{transform:none!important;filter:none!important;}
  .mode-toggle button.active{color:#fff!important;}

  .theme-box{display:flex;align-items:center;}
  .theme-lbl{display:none;}
  .theme-box select{
    width:auto;min-width:112px;padding:7px 14px;border-radius:999px;
    border:1px solid var(--bd2);background:var(--card);color:var(--fg);font-size:.8rem;font-weight:700;cursor:pointer;
  }

  /* === CONTENUTO PRINCIPALE & ACTION BAR === */
  .main{flex:1;width:100%;max-width:1240px;margin:0 auto;padding:18px 22px 36px;display:flex;flex-direction:column;gap:18px;}
  .mob-menu-btn{display:none!important;}

  /* Vecchia .topbar trasformata in barra azioni integrata e pulita */
  .topbar{
    position:static!important;background:var(--card);border:1px solid var(--bd);border-radius:var(--r);
    padding:12px 16px;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;
  }
  .quick-title{
    flex:1;min-width:200px;max-width:440px;display:flex;align-items:center;gap:9px;
    background:var(--input-bg);border:1px solid var(--bd);border-radius:999px;padding:8px 14px;
  }
  .quick-title svg{color:var(--muted);flex-shrink:0;}
  .quick-title input{background:transparent!important;border:none!important;box-shadow:none!important;color:var(--fg);outline:none;width:100%;font-size:.86rem;padding:0!important;}
  .top-acts{display:flex;flex-wrap:wrap;align-items:center;gap:8px;}

  .content{padding:0;width:100%;display:grid;gap:18px;}
  .view{display:none;gap:18px;}
  .view.active{display:grid;animation:macViewIn .38s var(--ease-mac) both;}
  .view.view-leaving{opacity:0!important;transform:translateY(-6px) scale(.99)!important;filter:blur(3px)!important;pointer-events:none;}

  @keyframes macViewIn{
    0%{opacity:0;transform:translateY(12px) scale(.988);filter:blur(3px);}
    100%{opacity:1;transform:translateY(0) scale(1);filter:blur(0);}
  }
  @keyframes macCardRise{
    0%{opacity:0;transform:translateY(10px) scale(.99);}
    100%{opacity:1;transform:translateY(0) scale(1);}
  }
  .card.mac-enter{animation:macCardRise .4s var(--ease-mac) both;}

  /* === TRANSIZIONE FLUIDA SEMPLICE <-> AVANZATA === */
  .adv-collapse{
    display:grid;grid-template-rows:1fr;opacity:1;transform:translateY(0) scale(1);filter:blur(0);
    transition:
      grid-template-rows .44s var(--ease-mac),
      opacity .32s var(--ease-mac),
      transform .44s var(--ease-mac),
      filter .3s var(--ease-mac),
      margin .44s var(--ease-mac);
  }
  .adv-collapse-inner{
    overflow:hidden;min-height:0;padding:12px;margin:-12px;
    transition:padding .44s var(--ease-mac), margin .44s var(--ease-mac);
  }
  html[data-ui-mode="simple"] .adv-collapse{
    grid-template-rows:0fr;opacity:0;transform:translateY(-8px) scale(.985);filter:blur(3px);
    pointer-events:none;margin-top:-18px!important;
  }
  html[data-ui-mode="simple"] .adv-collapse-inner{padding:0;margin:0;}
  .adv-inline{
    max-width:260px;overflow:hidden;white-space:nowrap;opacity:1;transform:scale(1);
    transition:max-width .36s var(--ease-mac), padding .36s var(--ease-mac), opacity .25s var(--ease-mac), transform .3s var(--ease-mac), margin .36s var(--ease-mac);
  }
  html[data-ui-mode="simple"] .adv-inline{
    max-width:0!important;padding-left:0!important;padding-right:0!important;border-width:0!important;
    margin-left:-8px!important;opacity:0!important;transform:scale(.85)!important;pointer-events:none!important;
  }

  /* === HEADERS, PROGRESS, ERROR === */
  .page-head{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;padding:2px 2px 0;}
  .page-head h1{margin:0;font-size:1.34rem;font-weight:800;letter-spacing:-.025em;}
  .page-head .sub{font-size:.82rem;color:var(--muted);margin-top:3px;}
  .page-head-acts{display:flex;gap:8px;flex-wrap:wrap;align-items:center;}

  .prog-banner{display:none;background:var(--card);border:1px solid var(--bd2);border-radius:var(--r);padding:13px 16px;}
  .prog-banner.active{display:block;animation:macViewIn .28s var(--ease-mac) both;}
  .prog-top{display:flex;justify-content:space-between;font-size:.83rem;margin-bottom:8px;font-weight:700;}
  .track{height:8px;background:var(--card2);border-radius:99px;overflow:hidden;}
  .fill{height:100%;background:linear-gradient(90deg,var(--p),var(--p-dark));border-radius:99px;transition:width .35s var(--ease-mac);}
  .fill.indet{width:35%;animation:slide 1.2s infinite ease-in-out;}
  @keyframes slide{0%{transform:translateX(-110%)}100%{transform:translateX(320%)}}

  .err-banner{
    display:none;background:var(--tag-err-bg);border:1px solid var(--tag-err-bd);
    color:var(--tag-err-fg);border-radius:var(--r-sm);padding:11px 15px;font-size:.84rem;font-weight:600;
  }

  /* === GRIGLIE & CARD ORDINATE === */
  .kpi-grid{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:14px;}
  .kpi{
    background:var(--card);border:1px solid var(--bd);border-radius:var(--r);padding:15px 16px;
    display:grid;gap:8px;transition:transform .28s var(--ease-mac), box-shadow .28s var(--ease-mac), border-color .22s;
  }
  .kpi:hover{transform:translateY(-2px);border-color:var(--bd2);}
  .kpi-top{display:flex;align-items:center;justify-content:space-between;gap:6px;}
  .kpi-ico{
    width:34px;height:34px;border-radius:10px;background:var(--card2);border:1px solid var(--bd);
    display:grid;place-items:center;color:var(--p);flex-shrink:0;
  }
  .kpi-label{font-size:.76rem;color:var(--muted);font-weight:600;}
  .kpi-val{font-size:1.35rem;font-weight:800;letter-spacing:-.02em;line-height:1.1;}
  .kpi-prev{font-size:.72rem;color:var(--dim);}

  .tag{
    font-size:.7rem;font-weight:700;padding:3px 9px;border-radius:999px;white-space:nowrap;
    background:var(--card2);color:var(--muted);border:1px solid var(--bd);display:inline-flex;align-items:center;
  }
  .tag.ok{background:var(--tag-ok-bg);color:var(--tag-ok-fg);border-color:var(--tag-ok-bd);}
  .tag.warn{background:var(--tag-warn-bg);color:var(--tag-warn-fg);border-color:var(--tag-warn-bd);}
  .tag.err{background:var(--tag-err-bg);color:var(--tag-err-fg);border-color:var(--tag-err-bd);}
  .tag.cyan{background:var(--tag-cyan-bg);color:var(--tag-cyan-fg);border-color:var(--tag-cyan-bd);}

  .bento{display:grid;grid-template-columns:1.35fr 1fr;gap:18px;align-items:start;}
  .bento > div{display:grid;gap:18px;align-content:start;}
  .cols2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:18px;align-items:start;}
  .cols3{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px;align-items:start;}

  .card{
    background:var(--card);border:1px solid var(--bd);border-radius:var(--r);padding:18px 20px;
    transition:transform .3s var(--ease-mac), box-shadow .3s var(--ease-mac), border-color .24s;
  }
  .card:hover{transform:translateY(-2px);}
  .card-h{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:14px;flex-wrap:wrap;}
  .card-h h2{margin:0;font-size:.98rem;font-weight:750;letter-spacing:-.01em;display:flex;align-items:center;gap:8px;}
  .muted{color:var(--muted);font-size:.8rem;}
  code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.88em;padding:1px 5px;border-radius:5px;background:var(--card2);}

  /* === PULSANTI, INPUT, SELECT, SWITCH === */
  button,.btn{
    cursor:pointer;border:1px solid var(--bd2);border-radius:999px;padding:9px 15px;
    font-size:.83rem;font-weight:650;color:var(--fg);background:var(--card2);
    text-decoration:none;display:inline-flex;align-items:center;justify-content:center;gap:7px;
    transition:transform .24s var(--ease-spring), box-shadow .24s var(--ease-mac), background .22s, filter .2s;
  }
  button:hover:not(:disabled),.btn:hover{transform:translateY(-1px);filter:brightness(1.06);}
  button:active:not(:disabled),.btn:active{transform:scale(.95);}
  button.primary{
    background:linear-gradient(135deg,var(--p),var(--p-dark));border-color:transparent;color:#fff;font-weight:700;
    box-shadow:0 6px 16px var(--p-glow);
  }
  button.amber{background:var(--tag-warn-bg);border-color:var(--tag-warn-bd);color:var(--tag-warn-fg);}
  button.cyan{background:var(--tag-cyan-bg);border-color:var(--tag-cyan-bd);color:var(--tag-cyan-fg);}
  button.danger{background:var(--tag-err-bg);border-color:var(--tag-err-bd);color:var(--tag-err-fg);}
  button.sm,.btn.sm{padding:6px 12px;font-size:.76rem;}
  button:disabled{opacity:.42;cursor:not-allowed;transform:none!important;}

  .form-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;}
  .fld{display:flex;flex-direction:column;gap:5px;font-size:.76rem;color:var(--muted);font-weight:650;}
  .fld-head{display:flex;justify-content:space-between;align-items:center;gap:8px;}
  select,input[type=text],input[type=number],textarea{
    background:var(--input-bg);color:var(--fg);border:1px solid var(--bd2);border-radius:var(--r-sm);
    padding:8px 11px;font-size:.85rem;font-weight:500;outline:none;width:100%;
    transition:border-color .2s, box-shadow .2s;
  }
  select:focus,input:focus,textarea:focus{border-color:var(--p);box-shadow:0 0 0 3px var(--p-glow);}
  input[type=range]{width:100%;accent-color:var(--p);cursor:pointer;margin:6px 0 2px;height:6px;border-radius:999px;}

  .sw-row{
    display:flex;align-items:center;justify-content:space-between;gap:14px;
    padding:12px 0;border-bottom:1px solid var(--bd);
  }
  .sw-row:last-child{border-bottom:none;padding-bottom:2px;}
  .sw-t{font-size:.87rem;font-weight:650;}
  .sw-d{font-size:.76rem;color:var(--muted);margin-top:2px;line-height:1.35;}
  .switch{position:relative;display:inline-block;width:46px;height:26px;flex-shrink:0;}
  .switch input{opacity:0;width:0;height:0;}
  .slider{
    position:absolute;cursor:pointer;inset:0;background:var(--card2);border-radius:999px;
    border:1px solid var(--bd2);transition:all .32s var(--ease-spring);
  }
  .slider:before{
    content:"";position:absolute;height:18px;width:18px;left:3px;bottom:3px;
    background:#dbe4f0;border-radius:50%;transition:all .32s var(--ease-spring);
    box-shadow:0 2px 5px rgba(0,0,0,.3);
  }
  .switch input:checked + .slider{background:var(--p);border-color:transparent;}
  .switch input:checked + .slider:before{transform:translateX(20px);background:#fff;}

  /* === SEZIONI SPECIFICHE === */
  svg.line-chart{width:100%;height:190px;display:block;}
  .donut-wrap{display:flex;align-items:center;justify-content:space-around;gap:16px;flex-wrap:wrap;}
  .legend{display:grid;gap:8px;font-size:.82rem;}
  .leg-item{display:flex;align-items:center;gap:8px;}
  .leg-dot{width:9px;height:9px;border-radius:50%;}
  .sim-row{padding:8px 0;}
  .sim-head{display:flex;justify-content:space-between;align-items:center;font-size:.82rem;margin-bottom:4px;font-weight:600;}
  .sim-head strong{color:var(--p);}
  .mel-row{display:flex;flex-wrap:wrap;gap:7px;margin-top:10px;}

  .gpio-card{background:var(--card2);border:1px solid var(--bd);border-radius:14px;padding:14px;display:grid;gap:10px;}
  .gpio-row{
    display:flex;justify-content:space-between;align-items:center;gap:8px;
    background:var(--input-bg);border:1px solid var(--bd);border-radius:10px;padding:9px 11px;font-size:.78rem;
  }
  .trig-box{background:var(--card2);border:1px solid var(--bd);border-radius:14px;padding:13px;display:grid;gap:10px;}
  .trig-title{font-size:.78rem;font-weight:800;letter-spacing:.04em;color:var(--p);display:flex;justify-content:space-between;align-items:center;}

  .id-live{
    margin-top:12px;padding:10px 14px;border-radius:12px;background:var(--card2);
    border:1px solid var(--bd2);align-items:center;gap:10px;font-size:.86rem;font-weight:600;
  }
  .id-active-card{border-color:var(--amber)!important;box-shadow:0 0 0 2px rgba(245,158,11,.28)!important;}
  .id-btn-on{background:var(--amber)!important;color:#111!important;border-color:transparent!important;font-weight:800;}
  .id-hit{border-color:var(--p)!important;box-shadow:0 0 0 3px var(--p-glow)!important;}

  .preview-box{
    background:var(--input-bg);border:1px dashed var(--bd2);border-radius:14px;
    min-height:210px;display:grid;place-items:center;padding:10px;overflow:hidden;
  }
  .preview-box img{max-width:100%;max-height:280px;border-radius:8px;box-shadow:0 4px 14px rgba(0,0,0,.18);}
  .thumbs{display:grid;grid-template-columns:repeat(auto-fill,minmax(145px,1fr));gap:14px;}
  .thumb{background:var(--card2);border:1px solid var(--bd);border-radius:14px;padding:10px;text-align:center;}
  .thumb img{width:100%;height:155px;object-fit:contain;background:var(--input-bg);border-radius:8px;display:block;margin-bottom:7px;}
  .thumb-acts{display:grid;grid-template-columns:repeat(4,1fr);gap:5px;margin-top:7px;}
  .thumb-acts button{padding:5px 0;font-size:.76rem;border-radius:8px;}

  .list-row{
    display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;
    padding:12px 0;border-bottom:1px solid var(--bd);
  }
  .list-row:last-child{border-bottom:none;padding-bottom:2px;}
  .log-box{
    background:var(--input-bg);border:1px solid var(--bd);border-radius:14px;padding:14px;
    max-height:420px;overflow:auto;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.78rem;line-height:1.5;
  }
  .log-line{padding:3px 0;border-bottom:1px solid var(--bd);}
  .log-line.ok{color:var(--tag-ok-fg);}.log-line.warn{color:var(--tag-warn-fg);}.log-line.err{color:var(--tag-err-fg);}

  /* Footer di sistema discreto e ordinato */
  .sys-footer{
    margin-top:6px;padding:12px 18px;border-radius:var(--r);
    background:var(--card);border:1px solid var(--bd);
    display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;
  }
  .sys-footer .pwr-row{display:flex;gap:8px;align-items:center;}

  .toast{
    position:fixed;bottom:20px;right:20px;z-index:200;background:var(--card);border:1px solid var(--p);
    color:var(--fg);padding:11px 18px;border-radius:999px;font-size:.84rem;font-weight:700;
    box-shadow:0 12px 28px rgba(0,0,0,.32);opacity:0;transform:translateY(14px) scale(.96);
    transition:all .28s var(--ease-spring);pointer-events:none;
  }
  .toast.show{opacity:1;transform:translateY(0) scale(1);}

  /* === TEMA SOFT UI MATTE (CHIARO OPACO ANTI-ABBAGLIAMENTO, STILE FOTO) === */
  [data-theme="neumorphic"]{
    --bg:#cfd7e2;--panel:#cfd7e2;--panel-glass:rgba(207,215,226,.86);
    --card:#d5dde8;--card2:#c9d2de;--input-bg:#cbd4e0;
    --bd:rgba(235,241,250,.55);--bd2:rgba(128,142,165,.36);
    --fg:#1e293b;--muted:#526178;--dim:#6f7f96;
    --p:#1e5eff;--p-dark:#12b4f2;--p-glow:rgba(30,94,255,.28);--bg-glow:rgba(18,180,242,.08);
    --amber:#d97706;--cyan:#0284c7;--err:#dc2626;
    --tag-ok-bg:rgba(21,128,61,.12);--tag-ok-fg:#166534;--tag-ok-bd:rgba(21,128,61,.28);
    --tag-warn-bg:rgba(180,83,9,.12);--tag-warn-fg:#92400e;--tag-warn-bd:rgba(180,83,9,.28);
    --tag-err-bg:rgba(185,28,28,.11);--tag-err-fg:#991b1b;--tag-err-bd:rgba(185,28,28,.28);
    --tag-cyan-bg:rgba(3,105,161,.12);--tag-cyan-fg:#075985;--tag-cyan-bd:rgba(3,105,161,.28);
    --r:22px;--r-sm:13px;
    --neu-out:7px 7px 15px rgba(132,146,168,.50), -6px -6px 14px rgba(235,241,250,.72);
    --neu-sm:4px 4px 9px rgba(132,146,168,.46), -3px -3px 8px rgba(235,241,250,.70);
    --neu-in:inset 3px 3px 7px rgba(132,146,168,.50), inset -3px -3px 7px rgba(235,241,250,.66);
    --neu-grad:linear-gradient(135deg,#1d5cff 0%,#12b5f2 100%);
    color-scheme:light;
  }
  [data-theme="neumorphic"] body{
    background:linear-gradient(160deg,#d6dee8 0%,#c9d2de 100%);
  }
  [data-theme="neumorphic"] .sidebar{
    border-bottom:1px solid rgba(235,241,250,.65);
    box-shadow:0 8px 22px rgba(132,146,168,.30);
  }
  [data-theme="neumorphic"] .logo{
    background:#d5dde8;border:1px solid rgba(235,241,250,.65);box-shadow:var(--neu-sm);color:#1d5cff;
  }
  [data-theme="neumorphic"] .logo svg{stroke:#1d5cff;color:#1d5cff;}
  [data-theme="neumorphic"] .card,
  [data-theme="neumorphic"] .kpi,
  [data-theme="neumorphic"] .topbar,
  [data-theme="neumorphic"] .prog-banner,
  [data-theme="neumorphic"] .sys-footer{
    background:#d5dde8;border:1px solid rgba(235,241,250,.62);box-shadow:var(--neu-out);
  }
  [data-theme="neumorphic"] .card:hover,
  [data-theme="neumorphic"] .kpi:hover{
    box-shadow:9px 9px 18px rgba(132,146,168,.56), -7px -7px 16px rgba(238,244,252,.78);
  }
  [data-theme="neumorphic"] .dev-box,
  [data-theme="neumorphic"] .mode-toggle,
  [data-theme="neumorphic"] .quick-title,
  [data-theme="neumorphic"] .trig-box,
  [data-theme="neumorphic"] .gpio-card,
  [data-theme="neumorphic"] .thumb,
  [data-theme="neumorphic"] .preview-box,
  [data-theme="neumorphic"] .log-box,
  [data-theme="neumorphic"] .id-live{
    background:#cfd7e2;border:1px solid rgba(235,241,250,.55);box-shadow:var(--neu-in);
  }
  [data-theme="neumorphic"] .gpio-row,
  [data-theme="neumorphic"] .kpi-ico{
    background:#d5dde8;border:1px solid rgba(235,241,250,.58);box-shadow:var(--neu-sm);
  }
  [data-theme="neumorphic"] .mode-thumb{
    background:var(--neu-grad);box-shadow:0 4px 12px rgba(29,92,255,.34);
  }
  [data-theme="neumorphic"] .nav-btn{color:#495870;}
  [data-theme="neumorphic"] .nav-btn:hover{background:#d5dde8;color:#1d5cff;box-shadow:var(--neu-sm);}
  [data-theme="neumorphic"] .nav-btn.active{
    background:#cfd7e2;border-color:rgba(235,241,250,.55);color:#1d5cff!important;box-shadow:var(--neu-in);
  }
  [data-theme="neumorphic"] button:not(.primary):not(.nav-btn):not(.danger):not(.amber):not(.cyan),
  [data-theme="neumorphic"] .btn:not(.primary){
    background:#d5dde8;color:#1e293b;border:1px solid rgba(235,241,250,.65);box-shadow:var(--neu-sm);
  }
  [data-theme="neumorphic"] button:not(.primary):not(.nav-btn):active,
  [data-theme="neumorphic"] .btn:active{box-shadow:var(--neu-in);}
  [data-theme="neumorphic"] button.primary{
    background:var(--neu-grad);color:#f3f7fc!important;
    box-shadow:4px 6px 14px rgba(29,92,255,.32), -3px -3px 8px rgba(235,241,250,.65);
  }
  [data-theme="neumorphic"] select,
  [data-theme="neumorphic"] input[type=text],
  [data-theme="neumorphic"] input[type=number],
  [data-theme="neumorphic"] textarea{
    background:#cbd4e0!important;color:#1e293b!important;
    border:1px solid rgba(235,241,250,.55)!important;box-shadow:var(--neu-in);
  }
  [data-theme="neumorphic"] .theme-box select{
    background:#d5dde8!important;box-shadow:var(--neu-sm);
  }
  [data-theme="neumorphic"] .switch .slider{
    background:#cbd4e0;border:1px solid rgba(235,241,250,.5);box-shadow:var(--neu-in);
  }
  [data-theme="neumorphic"] .switch .slider:before{
    background:#e6edf6;box-shadow:2px 2px 5px rgba(110,126,150,.55);
  }
  [data-theme="neumorphic"] .switch input:checked + .slider{
    background:linear-gradient(90deg,#1d5cff,#12b5f2);
    box-shadow:inset 2px 2px 5px rgba(10,45,140,.30), 0 4px 10px rgba(29,92,255,.26);
  }
  [data-theme="neumorphic"] .switch input:checked + .slider:before{background:#eef4fb;}
  [data-theme="neumorphic"] input[type=range]{background:#cbd4e0;box-shadow:var(--neu-in);}
  [data-theme="neumorphic"] .track{background:#cbd4e0;box-shadow:var(--neu-in);}
  [data-theme="neumorphic"] .toast{background:#d5dde8;box-shadow:var(--neu-out);}
  [data-theme="neumorphic"] svg line{stroke:rgba(82,97,120,.25);}
  [data-theme="neumorphic"] svg text{fill:#526178;}

  /* === RESPONSIVE TABLET & SMARTPHONE === */
  @media(max-width:1080px){
    .kpi-grid{grid-template-columns:repeat(3,minmax(0,1fr));}
    .cols3{grid-template-columns:repeat(2,minmax(0,1fr));}
    .dev-box{display:none;}
  }
  @media(max-width:860px){
    .sidebar{padding:10px 14px;gap:10px;}
    .topbar-left{flex:1 1 auto;}
    .topbar-right{order:2;gap:7px;}
    .nav{
      order:3;flex:1 0 100%;justify-content:flex-start;
      overflow-x:auto;-webkit-overflow-scrolling:touch;scrollbar-width:none;
      padding:4px 2px 2px;
    }
    .nav::-webkit-scrollbar{display:none;}
    .main{padding:14px 14px 32px;gap:14px;}
    .bento,.cols2,.cols3{grid-template-columns:1fr;}
    .page-head{flex-direction:column;align-items:stretch;}
    .page-head > button,.page-head > .primary{width:100%;}
    .topbar{padding:12px;}
    .quick-title{max-width:none;flex:1 0 100%;}
    .top-acts{width:100%;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;}
    .top-acts .primary{grid-column:1 / -1;min-height:42px;}
    .top-acts .tag{justify-content:center;padding:6px 10px;}
  }
  @media(max-width:560px){
    .brand-sub{display:none;}
    .brand-name{font-size:.96rem;}
    .logo{width:32px;height:32px;border-radius:10px;}
    .mode-toggle{min-width:138px;}
    .mode-toggle button{padding:5px 8px;font-size:.72rem;}
    .theme-box select{min-width:96px;padding:6px 10px;font-size:.75rem;}
    .kpi-grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;}
    .kpi{padding:12px 13px;}
    .kpi-val{font-size:1.18rem;}
    .card{padding:15px;}
    [data-theme="neumorphic"] .card,
    [data-theme="neumorphic"] .kpi,
    [data-theme="neumorphic"] .topbar{
      box-shadow:4px 4px 10px rgba(132,146,168,.46), -4px -4px 9px rgba(235,241,250,.66);
    }
    button,.btn{min-height:38px;}
    select,input[type=text],input[type=number],textarea{font-size:16px!important;min-height:40px;}
    .mel-row button{flex:1 1 calc(33% - 6px);}
    .list-row{flex-direction:column;align-items:stretch;}
    .list-row > div:last-child{display:flex;flex-wrap:wrap;gap:6px;}
    .sys-footer{flex-direction:column;align-items:stretch;text-align:center;}
    .sys-footer .pwr-row{display:grid;grid-template-columns:1fr 1fr;}
    .card:hover,.kpi:hover,button:hover{transform:none!important;}
  }

  /* === LAYOUT ORDINATO V3 + DRAWER FASCICOLO + MODALE MACOS === */
  .col-stack{display:grid;gap:18px;align-content:start;}
  .dash-main-grid{display:grid;grid-template-columns:1.25fr 1fr;gap:18px;align-items:stretch;}
  .console-card{display:flex;flex-direction:column;gap:14px;}
  .preview-card{display:flex;flex-direction:column;}
  .preview-card .preview-box{flex:1;min-height:270px;}
  .scan-btn-grid{
    display:grid;grid-template-columns:1.2fr 1fr 1fr;gap:10px;
    padding-top:14px;border-top:1px solid var(--bd);margin-top:auto;
  }
  .scan-btn-grid button{min-height:42px;text-align:center;}

  /* Pannello fascicolo dinamico (compare solo quando batch > 0) */
  .batch-drawer{
    display:grid;grid-template-rows:0fr;opacity:0;transform:translateY(-6px);
    transition:grid-template-rows .38s var(--ease-mac), opacity .28s var(--ease-mac), transform .38s var(--ease-mac), margin .38s var(--ease-mac);
    margin-top:-14px;pointer-events:none;
  }
  .batch-drawer.open{grid-template-rows:1fr;opacity:1;transform:translateY(0);margin-top:2px;pointer-events:auto;}
  .batch-drawer-inner{overflow:hidden;min-height:0;padding:4px;margin:-4px;}
  .batch-panel{
    background:var(--card2);border:1px solid var(--bd2);border-radius:16px;padding:13px 14px;
    display:grid;gap:12px;
  }
  .batch-panel-head{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;font-size:.86rem;}
  .batch-panel-acts{display:grid;grid-template-columns:1fr 1fr;gap:10px;}
  .batch-panel-acts button{min-height:40px;}
  [data-theme="neumorphic"] .batch-panel{background:#cfd7e2;border:1px solid rgba(235,241,250,.58);box-shadow:var(--neu-in);}

  .dash-adv-stack{display:grid;gap:18px;}
  .gpio-stack{display:grid;gap:10px;}

  /* Pulsante saned nella topbar */
  .top-saned-btn{
    display:inline-flex;align-items:center;gap:7px;padding:7px 13px!important;
    border-radius:999px!important;font-size:.77rem!important;font-weight:750!important;white-space:nowrap;
  }
  .top-saned-btn .dot{width:7px;height:7px;}

  /* Input password coerente con il resto */
  input[type=password]{
    background:var(--input-bg);color:var(--fg);border:1px solid var(--bd2);border-radius:var(--r-sm);
    padding:8px 11px;font-size:.85rem;font-weight:500;outline:none;width:100%;
    transition:border-color .2s, box-shadow .2s;
  }
  input[type=password]:focus{border-color:var(--p);box-shadow:0 0 0 3px var(--p-glow);}
  [data-theme="neumorphic"] input[type=password]{
    background:#cbd4e0!important;color:#1e293b!important;
    border:1px solid rgba(235,241,250,.55)!important;box-shadow:var(--neu-in);
  }

  /* Modale macOS Chiudi Fascicolo */
  .mac-modal-backdrop{
    position:fixed;inset:0;z-index:300;display:grid;place-items:center;padding:18px;
    background:rgba(15,23,42,.42);backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);
    opacity:0;pointer-events:none;transition:opacity .26s var(--ease-mac);
  }
  .mac-modal-backdrop.open{opacity:1;pointer-events:auto;}
  .mac-modal{
    width:100%;max-width:440px;background:var(--card);border:1px solid var(--bd2);border-radius:22px;
    padding:22px;box-shadow:0 24px 60px rgba(0,0,0,.38);
    transform:translateY(16px) scale(.94);transition:transform .34s var(--ease-spring);
  }
  .mac-modal-backdrop.open .mac-modal{transform:translateY(0) scale(1);}
  [data-theme="neumorphic"] .mac-modal{background:#d5dde8;border:1px solid rgba(235,241,250,.72);box-shadow:var(--neu-out), 0 22px 50px rgba(30,41,59,.26);}
  .mac-modal-head{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;}
  .mac-modal-head h3{margin:0;font-size:1.1rem;font-weight:800;letter-spacing:-.02em;}
  .mac-modal-choices{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:16px;}
  .mac-modal-choices button{min-height:44px;}
  .mac-modal-foot{display:flex;justify-content:flex-end;margin-top:14px;}

  @media(max-width:920px){
    .dash-main-grid{grid-template-columns:1fr;}
    .scan-btn-grid{grid-template-columns:1fr;}
  }
  @media(max-width:560px){
    .top-saned-btn{padding:6px 10px!important;font-size:.73rem!important;}
    .batch-panel-acts,.mac-modal-choices{grid-template-columns:1fr;}
    input[type=password]{font-size:16px!important;min-height:40px;}
    .page-head-acts{display:grid;grid-template-columns:1fr 1fr;width:100%;}
    .page-head-acts .primary{grid-column:1 / -1;}
  }


  /* === TEMA CLOUD UI === */
  [data-theme="cloud-ui"]{
    --bg:#0c0b12;--panel:#12111b;--panel-glass:rgba(16,15,24,.82);
    --card:#161520;--card2:#1e1c2b;--input-bg:#100f18;
    --bd:rgba(255,255,255,.075);--bd2:rgba(155,128,255,.20);
    --fg:#f4f3fa;--muted:#9490aa;--dim:#625f78;
    --p:#8462ff;--p-dark:#6338f5;--p-glow:rgba(132,98,255,.38);--bg-glow:rgba(124,92,255,.20);
    --amber:#f59e0b;--cyan:#38bdf8;--err:#f87171;
    --tag-ok-bg:rgba(132,98,255,.18);--tag-ok-fg:#c9b8ff;--tag-ok-bd:rgba(132,98,255,.42);
    --tag-warn-bg:rgba(245,158,11,.16);--tag-warn-fg:#fcd34d;--tag-warn-bd:rgba(245,158,11,.36);
    --tag-err-bg:rgba(248,113,113,.15);--tag-err-fg:#fca5a5;--tag-err-bd:rgba(248,113,113,.35);
    --tag-cyan-bg:rgba(56,189,248,.16);--tag-cyan-fg:#7dd3fc;--tag-cyan-bd:rgba(56,189,248,.38);
    --r:20px;--r-sm:12px;
    --cloud-grad:linear-gradient(135deg,#8a69ff 0%,#663cf5 100%);
    --cloud-card:linear-gradient(180deg,rgba(28,26,40,.92) 0%,rgba(19,18,28,.96) 100%);
    --cloud-shadow:0 12px 32px rgba(0,0,0,.42), inset 0 1px 0 rgba(255,255,255,.06);
    color-scheme:dark;
  }
  [data-theme="cloud-ui"] body{
    background:
      radial-gradient(760px 460px at 10% -8%,rgba(124,92,255,.24),transparent 60%),
      radial-gradient(640px 400px at 90% 0%,rgba(99,56,245,.15),transparent 58%),
      #0c0b12;
  }
  [data-theme="cloud-ui"] .sidebar{
    background:rgba(16,15,24,.82);
    border-bottom:1px solid rgba(255,255,255,.075);
    box-shadow:0 10px 30px rgba(0,0,0,.45);
  }
  [data-theme="cloud-ui"] .logo{
    background:var(--cloud-grad);
    box-shadow:0 6px 22px rgba(132,98,255,.46), inset 0 1px 0 rgba(255,255,255,.28);
    color:#fff;
  }
  [data-theme="cloud-ui"] .dev-box{
    background:rgba(24,22,35,.9);border:1px solid rgba(255,255,255,.08);
    box-shadow:inset 0 1px 0 rgba(255,255,255,.05);
  }
  [data-theme="cloud-ui"] .nav-btn{color:#9a96b2;}
  [data-theme="cloud-ui"] .nav-btn:hover{
    background:rgba(255,255,255,.055);color:#fff;
  }
  [data-theme="cloud-ui"] .nav-btn.active{
    background:var(--cloud-grad);border-color:rgba(255,255,255,.16);color:#fff!important;
    box-shadow:0 6px 20px rgba(124,92,255,.44), inset 0 1px 0 rgba(255,255,255,.24);
  }
  [data-theme="cloud-ui"] .nav-btn.active svg{color:#fff;}
  [data-theme="cloud-ui"] .nav-badge{background:rgba(132,98,255,.28);color:#e4dcff;}

  /* Segmented control stile pillola bianca ("Recently Opened") */
  [data-theme="cloud-ui"] .mode-toggle{
    background:#12111c;border:1px solid rgba(255,255,255,.08);
    box-shadow:inset 0 2px 6px rgba(0,0,0,.45);
  }
  [data-theme="cloud-ui"] .mode-thumb{
    background:#f6f6fc;
    box-shadow:0 4px 14px rgba(0,0,0,.38);
  }
  [data-theme="cloud-ui"] .mode-toggle button.active{color:#12111c!important;}

  [data-theme="cloud-ui"] .theme-box select{
    background:#191726!important;border:1px solid rgba(255,255,255,.09)!important;color:#f4f3fa!important;
  }
  [data-theme="cloud-ui"] .card,
  [data-theme="cloud-ui"] .kpi,
  [data-theme="cloud-ui"] .prog-banner,
  [data-theme="cloud-ui"] .sys-footer{
    background:var(--cloud-card);
    border:1px solid rgba(255,255,255,.075);
    box-shadow:var(--cloud-shadow);
  }
  [data-theme="cloud-ui"] .console-card{
    background:
      radial-gradient(420px 220px at 0% 0%,rgba(132,98,255,.16),transparent 68%),
      var(--cloud-card);
    border-color:rgba(155,128,255,.16);
  }
  [data-theme="cloud-ui"] .card:hover,
  [data-theme="cloud-ui"] .kpi:hover{
    border-color:rgba(155,128,255,.32);
    box-shadow:0 16px 38px rgba(0,0,0,.52), 0 0 0 1px rgba(132,98,255,.12), inset 0 1px 0 rgba(255,255,255,.08);
  }
  [data-theme="cloud-ui"] .kpi-ico{
    background:rgba(132,98,255,.15);border-color:rgba(132,98,255,.28);color:#b29aff;
  }
  [data-theme="cloud-ui"] button:not(.primary):not(.nav-btn):not(.danger):not(.amber):not(.cyan),
  [data-theme="cloud-ui"] .btn:not(.primary){
    background:#1d1b2b;color:#eceaf6;border:1px solid rgba(255,255,255,.09);
    box-shadow:inset 0 1px 0 rgba(255,255,255,.05);
  }
  [data-theme="cloud-ui"] button:not(.primary):not(.nav-btn):hover:not(:disabled),
  [data-theme="cloud-ui"] .btn:not(.primary):hover{
    background:#252236;border-color:rgba(155,128,255,.36);
  }
  [data-theme="cloud-ui"] button.primary{
    background:var(--cloud-grad);color:#fff!important;border:1px solid rgba(255,255,255,.16);
    box-shadow:0 8px 22px rgba(124,92,255,.42), inset 0 1px 0 rgba(255,255,255,.24);
  }
  [data-theme="cloud-ui"] select,
  [data-theme="cloud-ui"] input[type=text],
  [data-theme="cloud-ui"] input[type=number],
  [data-theme="cloud-ui"] input[type=password],
  [data-theme="cloud-ui"] textarea{
    background:#100f18!important;color:#f4f3fa!important;
    border:1px solid rgba(255,255,255,.09)!important;
  }
  [data-theme="cloud-ui"] select:focus,
  [data-theme="cloud-ui"] input:focus,
  [data-theme="cloud-ui"] textarea:focus{
    border-color:#8a69ff!important;box-shadow:0 0 0 3px rgba(132,98,255,.26)!important;
  }
  [data-theme="cloud-ui"] .batch-panel,
  [data-theme="cloud-ui"] .trig-box,
  [data-theme="cloud-ui"] .gpio-card,
  [data-theme="cloud-ui"] .thumb,
  [data-theme="cloud-ui"] .id-live{
    background:rgba(18,17,27,.86);border:1px solid rgba(255,255,255,.075);
  }
  [data-theme="cloud-ui"] .batch-panel{
    border-color:rgba(132,98,255,.34);
    background:radial-gradient(320px 140px at 0% 0%,rgba(132,98,255,.14),transparent 70%),rgba(18,17,27,.92);
  }
  [data-theme="cloud-ui"] .gpio-row,
  [data-theme="cloud-ui"] .preview-box,
  [data-theme="cloud-ui"] .log-box{
    background:#0f0e17;border-color:rgba(255,255,255,.075);
  }
  [data-theme="cloud-ui"] .switch .slider{
    background:#12111c;border-color:rgba(255,255,255,.12);
  }
  [data-theme="cloud-ui"] .switch input:checked + .slider{
    background:var(--cloud-grad);box-shadow:0 0 14px rgba(132,98,255,.45);
  }
  [data-theme="cloud-ui"] .track{background:#12111c;border:1px solid rgba(255,255,255,.06);}
  [data-theme="cloud-ui"] .fill{background:linear-gradient(90deg,#6338f5,#8a69ff,#b69dff);}
  [data-theme="cloud-ui"] .mac-modal{
    background:radial-gradient(360px 180px at 0% 0%,rgba(132,98,255,.16),transparent 65%),#161522;
    border:1px solid rgba(155,128,255,.26);
    box-shadow:0 28px 70px rgba(0,0,0,.65);
  }
  [data-theme="cloud-ui"] .toast{
    background:#1a1828;border-color:#8a69ff;
    box-shadow:0 12px 32px rgba(0,0,0,.55), 0 0 20px rgba(132,98,255,.25);
  }
  [data-theme="cloud-ui"] svg line{stroke:rgba(255,255,255,.08);}
  [data-theme="cloud-ui"] svg text{fill:#9490aa;}
  /* === END TEMA CLOUD UI === */


  /* === POLISH V4 === */
  .brand-info{display:flex;flex-direction:column;gap:2px;min-width:0;}
  .brand-title-row{display:flex;align-items:center;gap:8px;}
  .brand-sub{max-width:210px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
  .dash-thumbs{display:grid;grid-template-columns:repeat(auto-fill,minmax(112px,1fr));gap:10px;}
  .dash-thumbs .thumb{padding:7px;border-radius:12px;}
  .dash-thumbs .thumb img{height:112px;margin-bottom:5px;}
  .trig-box.id-hit{border-color:var(--p)!important;box-shadow:0 0 0 2px var(--p-glow)!important;}

  /* Footer sempre in fondo alla pagina + controlli a destra */
  .main{flex:1 0 auto;display:flex;flex-direction:column;}
  .sys-footer{
    margin-top:auto!important;padding:11px 16px;
    display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;
  }
  .footer-right{display:flex;align-items:center;gap:10px;margin-left:auto;}
  .pwr-menu-wrap{position:relative;display:inline-flex;align-items:center;}
  .icon-btn{
    width:38px;height:38px;min-height:38px!important;padding:0!important;border-radius:999px!important;
    display:inline-grid;place-items:center;flex-shrink:0;
  }
  .pwr-popover{
    position:absolute;right:0;bottom:calc(100% + 10px);z-index:160;min-width:136px;padding:6px;
    border-radius:16px;background:var(--card);border:1px solid var(--bd2);
    box-shadow:0 16px 38px rgba(0,0,0,.38);
    opacity:0;transform:translateY(8px) scale(.94);pointer-events:none;
    transition:opacity .22s var(--ease-mac), transform .28s var(--ease-spring);
  }
  .pwr-popover.open{opacity:1;transform:translateY(0) scale(1);pointer-events:auto;}
  .pwr-pop-item{
    width:100%;justify-content:flex-start!important;padding:9px 13px!important;
    border-radius:11px!important;border:1px solid transparent!important;background:transparent!important;
    box-shadow:none!important;font-size:.84rem!important;font-weight:700!important;
  }
  .pwr-pop-item:hover{background:var(--card2)!important;transform:none!important;}
  [data-theme="neumorphic"] .pwr-popover{background:#d5dde8;border:1px solid rgba(235,241,250,.72);box-shadow:var(--neu-out);}
  [data-theme="neumorphic"] .pwr-pop-item:hover{background:#cfd7e2!important;box-shadow:var(--neu-in)!important;}
  [data-theme="cloud-ui"] .pwr-popover{background:#181625;border:1px solid rgba(155,128,255,.28);box-shadow:0 20px 44px rgba(0,0,0,.62);}
  [data-theme="cloud-ui"] .pwr-pop-item:hover{background:rgba(132,98,255,.18)!important;color:#fff!important;}

  @media(max-width:560px){
    .brand-sub{display:block!important;font-size:.66rem;max-width:145px;}
    .sys-footer{flex-direction:row!important;align-items:center!important;text-align:left!important;padding:10px 12px;}
    .sys-footer #sideSys{font-size:.73rem;flex:1 1 auto;min-width:120px;}
    .footer-right{margin-left:auto;gap:8px;}
    .dash-thumbs{grid-template-columns:repeat(2,minmax(0,1fr));}
  }
  /* === END POLISH V4 === */


  /* === LIGHTBOX ANTEPRIME === */
  body.lb-open{overflow:hidden!important;}
  #previewBox img, .thumb img{
    cursor:zoom-in;
    transition:transform .26s var(--ease-spring), box-shadow .26s var(--ease-mac);
  }
  #previewBox img:hover, .thumb img:hover{
    transform:scale(1.025);
    box-shadow:0 8px 22px rgba(0,0,0,.28);
  }
  .lb-backdrop{
    position:fixed;inset:0;z-index:400;display:flex;flex-direction:column;
    background:rgba(10,12,18,.84);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);
    opacity:0;pointer-events:none;transition:opacity .26s var(--ease-mac);
  }
  .lb-backdrop.open{opacity:1;pointer-events:auto;}
  .lb-bar{
    display:flex;align-items:center;justify-content:space-between;gap:12px;
    padding:12px 18px;flex-shrink:0;
    background:rgba(15,17,24,.68);border-bottom:1px solid rgba(255,255,255,.1);
    color:#f3f5fa;
  }
  .lb-cap{
    font-size:.88rem;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
  }
  .lb-acts{display:flex;align-items:center;gap:8px;flex-shrink:0;}
  .lb-acts button{
    background:rgba(255,255,255,.12)!important;color:#fff!important;
    border:1px solid rgba(255,255,255,.18)!important;box-shadow:none!important;
    min-height:34px!important;padding:6px 12px!important;
  }
  .lb-acts button:hover{background:rgba(255,255,255,.22)!important;}
  .lb-stage{
    flex:1;min-height:0;overflow:auto;display:flex;align-items:center;justify-content:center;
    padding:18px;-webkit-overflow-scrolling:touch;
  }
  .lb-stage.zoomed{align-items:flex-start;justify-content:flex-start;}
  #lbImg{
    max-width:94vw;max-height:calc(100vh - 96px);width:auto;height:auto;object-fit:contain;
    border-radius:12px;box-shadow:0 22px 60px rgba(0,0,0,.55);cursor:zoom-in;
    transform:scale(.92);transition:transform .32s var(--ease-spring);
  }
  .lb-backdrop.open #lbImg{transform:scale(1);}
  #lbImg.zoomed{
    max-width:none;max-height:none;width:min(1650px, 185vw);cursor:zoom-out;margin:0 auto;
  }
  @media(max-width:560px){
    .lb-bar{padding:10px 12px;}
    .lb-cap{font-size:.78rem;}
    .lb-acts{gap:5px;}
    .lb-acts button{padding:5px 10px!important;font-size:.75rem!important;}
    .lb-stage{padding:10px;}
    #lbImg{max-width:96vw;max-height:calc(100vh - 82px);border-radius:8px;}
  }
  /* === END LIGHTBOX ANTEPRIME === */


  /* === NAV SCROLL HINT === */
  .nav-scroll-wrap{
    position:relative;flex:1 1 auto;min-width:0;
    display:flex;flex-direction:column;align-items:stretch;
  }
  .nav-scroll-row{
    position:relative;display:flex;align-items:center;min-width:0;width:100%;
  }
  .nav-scroll-wrap .nav{
    flex:1 1 auto;width:100%;overflow-x:auto;scrollbar-width:none;
    -webkit-overflow-scrolling:touch;scroll-behavior:smooth;
  }
  .nav-scroll-wrap .nav::-webkit-scrollbar{display:none;}
  .nav-scroll-wrap.is-scrollable .nav{justify-content:flex-start;}

  /* Sfumatura dinamica ai bordi quando ci sono altre schede fuori schermo */
  .nav-scroll-wrap.can-right:not(.can-left) .nav{
    -webkit-mask-image:linear-gradient(to right,#000 0%,#000 calc(100% - 36px),transparent 100%);
    mask-image:linear-gradient(to right,#000 0%,#000 calc(100% - 36px),transparent 100%);
  }
  .nav-scroll-wrap.can-left:not(.can-right) .nav{
    -webkit-mask-image:linear-gradient(to right,transparent 0%,#000 36px,#000 100%);
    mask-image:linear-gradient(to right,transparent 0%,#000 36px,#000 100%);
  }
  .nav-scroll-wrap.can-left.can-right .nav{
    -webkit-mask-image:linear-gradient(to right,transparent 0%,#000 36px,#000 calc(100% - 36px),transparent 100%);
    mask-image:linear-gradient(to right,transparent 0%,#000 36px,#000 calc(100% - 36px),transparent 100%);
  }

  /* Frecce flottanti cliccabili sinistra/destra */
  .nav-arrow{
    position:absolute;top:50%;transform:translateY(-50%) scale(.84);z-index:6;
    width:26px;height:26px;min-height:26px!important;padding:0!important;border-radius:999px!important;
    display:inline-grid;place-items:center;font-size:.95rem;line-height:1;font-weight:800;
    opacity:0;pointer-events:none;
    background:var(--card2)!important;color:var(--fg)!important;border:1px solid var(--bd2)!important;
    box-shadow:0 4px 12px rgba(0,0,0,.28)!important;
    transition:opacity .24s var(--ease-mac), transform .28s var(--ease-spring), box-shadow .24s;
  }
  .nav-arrow.left{left:2px;}
  .nav-arrow.right{right:2px;}
  .nav-scroll-wrap.can-left .nav-arrow.left{opacity:.95;pointer-events:auto;transform:translateY(-50%) scale(1);}
  .nav-scroll-wrap.can-right .nav-arrow.right{
    opacity:.96;pointer-events:auto;transform:translateY(-50%) scale(1);
    animation:navArrowNudge 2.1s ease-in-out infinite;
  }
  .nav-scroll-wrap.nav-hint-pulse .nav-arrow.right{
    background:var(--p)!important;color:#fff!important;border-color:transparent!important;
    box-shadow:0 0 0 4px var(--p-glow), 0 4px 14px var(--p-glow)!important;
  }
  @keyframes navArrowNudge{
    0%,100%{transform:translateY(-50%) translateX(0);}
    50%{transform:translateY(-50%) translateX(3px);}
  }
  [data-theme="neumorphic"] .nav-arrow{
    background:#d5dde8!important;color:#1d5cff!important;
    border:1px solid rgba(235,241,250,.72)!important;box-shadow:var(--neu-sm)!important;
  }
  [data-theme="cloud-ui"] .nav-arrow{
    background:#221f35!important;color:#c9b8ff!important;
    border:1px solid rgba(155,128,255,.35)!important;
  }

  /* Micro barra di scorrimento sotto i tab (visibile solo se scorrevole) */
  .nav-scroll-track{
    height:0;opacity:0;margin-top:0;border-radius:999px;overflow:hidden;
    background:var(--bd);transition:height .24s var(--ease-mac), opacity .24s var(--ease-mac), margin .24s var(--ease-mac);
  }
  .nav-scroll-wrap.is-scrollable .nav-scroll-track{height:3px;opacity:1;margin-top:4px;}
  .nav-scroll-thumb{
    height:100%;width:45%;border-radius:999px;background:var(--p);opacity:.78;
    transform:translateX(0);transition:opacity .2s;
  }
  .nav-scroll-wrap.nav-hint-pulse .nav-scroll-thumb{opacity:1;box-shadow:0 0 8px var(--p-glow);}

  @media(max-width:860px){
    .nav-scroll-wrap{order:3;flex:1 0 100%;width:100%;}
    .nav-scroll-wrap .nav{order:initial;flex:1 1 auto;padding:4px 28px 4px 4px;}
  }
  /* === END NAV SCROLL HINT === */


  /* === FOOTER LAMP TIMER === */
  .sys-footer{
    display:grid!important;grid-template-columns:1fr auto 1fr;align-items:center;gap:12px;
  }
  .sys-footer #sideSys{justify-self:start;}
  .sys-footer .footer-right{justify-self:end;margin-left:0;}
  .lamp-timer-pill{
    justify-self:center;display:inline-flex;align-items:center;gap:9px;
    padding:6px 14px;border-radius:999px;
    background:var(--card2);border:1px solid var(--bd2);
    font-size:.78rem;font-weight:650;color:var(--muted);
    transition:border-color .28s var(--ease-mac), box-shadow .28s var(--ease-mac), color .25s;
  }
  .lamp-timer-pill.is-warm{border-color:var(--tag-warn-bd);color:var(--fg);}
  .lamp-timer-pill.is-busy{border-color:var(--p);color:var(--fg);box-shadow:0 0 0 2px var(--p-glow);}
  .lamp-timer-pill.is-saned{border-color:var(--tag-cyan-bd);color:var(--tag-cyan-fg);}
  .flt-label{white-space:nowrap;}
  .flt-time{
    font-variant-numeric:tabular-nums;font-size:.84rem;font-weight:800;letter-spacing:.02em;
    color:var(--fg);min-width:44px;text-align:right;
  }
  .lamp-timer-pill.is-warm .flt-time{color:var(--amber);}
  .lamp-timer-pill.is-busy .flt-time{color:var(--p);}
  .flt-bar{
    width:58px;height:5px;border-radius:999px;background:var(--input-bg);
    overflow:hidden;border:1px solid var(--bd);flex-shrink:0;
  }
  .flt-fill{
    display:block;height:100%;width:0%;border-radius:999px;
    background:var(--dim);transition:width .45s linear, background .25s;
  }
  .lamp-timer-pill.is-warm .flt-fill{background:linear-gradient(90deg,var(--amber),var(--p));}
  .lamp-timer-pill.is-busy .flt-fill{background:var(--p);width:100%!important;}
  [data-theme="neumorphic"] .lamp-timer-pill{
    background:#cfd7e2;border:1px solid rgba(235,241,250,.58);box-shadow:var(--neu-in);
  }
  [data-theme="cloud-ui"] .lamp-timer-pill{
    background:#12111c;border:1px solid rgba(255,255,255,.09);
  }
  [data-theme="cloud-ui"] .lamp-timer-pill.is-warm{
    border-color:rgba(245,158,11,.42);box-shadow:0 0 16px rgba(245,158,11,.12);
  }
  @media(max-width:760px){
    .sys-footer{
      display:flex!important;flex-wrap:wrap;justify-content:space-between;gap:10px;
    }
    .lamp-timer-pill{
      order:-1;width:100%;justify-content:center;padding:8px 14px;
    }
    .flt-bar{flex:1;max-width:96px;}
  }
  /* === END FOOTER LAMP TIMER === */


  /* === MOBILE LIQUID GLASS DOCK === */
  .mob-dock-shell{display:none;}

  @media(max-width:860px){
    /* Topbar pulita: via la barra tab scorrevole e via il doppio timer nel footer */
    #navScrollWrap, #footerLampTimer{display:none!important;}
    .sidebar{padding:10px 14px!important;gap:8px 10px!important;}
    .main{padding-bottom:164px!important;}
    .toast{bottom:156px!important;right:14px!important;left:14px!important;text-align:center;}

    body.lb-open .mob-dock-shell{
      opacity:0;transform:translateY(24px);pointer-events:none;
    }

    .mob-dock-shell{
      position:fixed;left:0;right:0;bottom:0;z-index:140;
      display:flex;flex-direction:column;align-items:center;gap:9px;
      padding:0 12px calc(10px + env(safe-area-inset-bottom, 0px));
      pointer-events:none;
      transition:opacity .26s var(--ease-mac), transform .32s var(--ease-mac);
    }

    /* Superficie Liquid Glass calibrata (default Paperless Dark) */
    .lg-glass{
      pointer-events:auto;position:relative;overflow:hidden;
      background:linear-gradient(180deg,rgba(26,36,31,.78) 0%,rgba(14,20,17,.84) 100%);
      backdrop-filter:blur(26px) saturate(185%);-webkit-backdrop-filter:blur(26px) saturate(185%);
      border:1px solid rgba(255,255,255,.14);
      box-shadow:
        0 14px 36px rgba(0,0,0,.52),
        inset 0 1px 0.5px rgba(255,255,255,.22),
        inset 0 -1px 0 rgba(34,197,94,.16);
      transition:background .34s var(--ease-mac), border-color .34s var(--ease-mac), box-shadow .34s var(--ease-mac);
    }
    [data-theme="cloud-ui"] .lg-glass{
      background:linear-gradient(180deg,rgba(36,33,54,.76) 0%,rgba(18,17,29,.84) 100%);
      border-color:rgba(255,255,255,.15);
      box-shadow:
        0 14px 38px rgba(0,0,0,.58),
        inset 0 1px 0.5px rgba(255,255,255,.24),
        inset 0 -1px 0 rgba(132,98,255,.20);
    }
    [data-theme="neumorphic"] .lg-glass{
      background:linear-gradient(180deg,rgba(232,238,246,.76) 0%,rgba(210,219,232,.82) 100%);
      border-color:rgba(255,255,255,.76);
      box-shadow:
        0 14px 32px rgba(96,112,138,.34),
        inset 0 1.5px 0 rgba(255,255,255,.90),
        inset 0 -1px 0 rgba(132,146,168,.22);
    }

    /* Mini-barra lampada flottante */
    .mob-lamp-pill{
      width:100%;max-width:460px;border-radius:24px;
      padding:8px 10px 9px 10px;
      display:flex;align-items:center;justify-content:space-between;gap:10px;
    }
    .mob-lamp-left{display:flex;align-items:center;gap:10px;min-width:0;flex:1;}
    .mob-lamp-ico{
      width:36px;height:36px;border-radius:12px;flex-shrink:0;
      display:grid;place-items:center;
      background:rgba(255,255,255,.08);border:1px solid rgba(255,255,255,.12);
      color:var(--muted);transition:all .28s var(--ease-mac);
    }
    [data-theme="neumorphic"] .mob-lamp-ico{
      background:rgba(255,255,255,.55);border-color:rgba(255,255,255,.85);color:#526178;
    }
    .mob-lamp-pill.is-warm .mob-lamp-ico{
      background:rgba(245,158,11,.18);border-color:rgba(245,158,11,.42);color:var(--amber);
      box-shadow:0 0 14px rgba(245,158,11,.22);
    }
    .mob-lamp-pill.is-busy .mob-lamp-ico{
      background:var(--p-glow);border-color:var(--p);color:var(--p);
      box-shadow:0 0 14px var(--p-glow);
    }
    .mob-lamp-pill.is-saned .mob-lamp-ico{
      background:var(--tag-cyan-bg);border-color:var(--tag-cyan-bd);color:var(--cyan);
    }
    .mob-lamp-txt{min-width:0;display:flex;flex-direction:column;gap:1px;}
    .mob-lamp-title{
      font-size:.82rem;font-weight:750;color:var(--fg);line-height:1.15;
      white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
      font-variant-numeric:tabular-nums;
    }
    .mob-lamp-sub{
      font-size:.7rem;color:var(--muted);line-height:1.2;
      white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
    }
    .mob-lamp-acts{display:flex;align-items:center;gap:6px;flex-shrink:0;}
    .mob-pill-act{
      width:36px;height:36px;min-height:36px!important;padding:0!important;
      border-radius:999px!important;display:inline-grid;place-items:center;
      background:rgba(255,255,255,.09)!important;border:1px solid rgba(255,255,255,.14)!important;
      color:var(--fg)!important;box-shadow:none!important;
    }
    [data-theme="neumorphic"] .mob-pill-act{
      background:rgba(255,255,255,.56)!important;border-color:rgba(255,255,255,.86)!important;color:#1e293b!important;
    }
    .mob-pill-act.is-warm-act{
      background:rgba(245,158,11,.18)!important;border-color:rgba(245,158,11,.42)!important;color:var(--amber)!important;
    }
    .mob-pill-act.primary-ico{
      background:linear-gradient(135deg,var(--p),var(--p-dark))!important;
      border-color:transparent!important;color:#fff!important;
      box-shadow:0 4px 14px var(--p-glow)!important;
    }
    .mob-lamp-prog{
      position:absolute;left:16px;right:16px;bottom:0;height:2.5px;
      border-radius:99px;background:rgba(255,255,255,.07);overflow:hidden;
    }
    [data-theme="neumorphic"] .mob-lamp-prog{background:rgba(82,97,120,.14);}
    #mobLampProgFill{
      display:block;height:100%;width:0%;border-radius:99px;
      background:var(--dim);transition:width .45s linear, background .25s;
    }
    .mob-lamp-pill.is-warm #mobLampProgFill{background:linear-gradient(90deg,var(--amber),var(--p));}
    .mob-lamp-pill.is-busy #mobLampProgFill{background:linear-gradient(90deg,var(--p),var(--p-dark));}
    .mob-lamp-pill.is-saned #mobLampProgFill{background:var(--cyan);width:100%!important;}

    /* Dock tab flottante in basso */
    .mob-tab-bar{
      width:100%;max-width:460px;border-radius:999px;padding:5px;
      display:flex;align-items:center;justify-content:center;gap:2px;
      transition:max-width .42s var(--ease-mac), background .34s var(--ease-mac), border-color .34s var(--ease-mac), box-shadow .34s var(--ease-mac);
    }
    html[data-ui-mode="simple"] .mob-tab-bar{max-width:236px;}

    /* Lente Liquid Glass scorrevole dietro il tab attivo */
    .mob-tab-ind{
      position:absolute;top:5px;bottom:5px;left:0;width:0;border-radius:999px;
      pointer-events:none;z-index:0;opacity:0;
      background:rgba(34,197,94,.20);border:1px solid rgba(34,197,94,.34);
      box-shadow:inset 0 1px 0 rgba(255,255,255,.26), 0 4px 12px rgba(0,0,0,.20);
      transition:transform .38s var(--ease-spring), width .38s var(--ease-spring), opacity .22s;
    }
    [data-theme="cloud-ui"] .mob-tab-ind{
      background:linear-gradient(135deg,rgba(138,105,255,.30),rgba(99,56,245,.24));
      border-color:rgba(182,157,255,.42);
      box-shadow:inset 0 1px 0 rgba(255,255,255,.28), 0 4px 14px rgba(124,92,255,.28);
    }
    [data-theme="neumorphic"] .mob-tab-ind{
      background:rgba(255,255,255,.72);
      border-color:rgba(255,255,255,.95);
      box-shadow:0 4px 14px rgba(29,92,255,.16), inset 0 1px 0 #fff;
    }

    .mob-tab{
      position:relative;z-index:1;flex:1 1 0;min-width:0;min-height:50px!important;
      padding:6px 4px!important;border-radius:999px!important;
      border:none!important;background:transparent!important;box-shadow:none!important;
      display:flex;flex-direction:column;align-items:center;justify-content:center;gap:3px;
      color:var(--muted)!important;font-size:.66rem!important;font-weight:700!important;line-height:1;
      overflow:hidden;
      transition:
        flex .38s var(--ease-mac),
        max-width .38s var(--ease-mac),
        opacity .26s var(--ease-mac),
        transform .26s var(--ease-spring),
        color .22s;
    }
    .mob-tab:hover{transform:none!important;filter:none!important;}
    .mob-tab:active{transform:scale(.92)!important;}
    .mob-tab svg{width:20px;height:20px;flex-shrink:0;transition:transform .28s var(--ease-spring);}
    .mob-tab span{white-space:nowrap;}
    .mob-tab.active{color:var(--fg)!important;}
    .mob-tab.active svg{color:var(--p);transform:translateY(-1px) scale(1.06);}
    [data-theme="cloud-ui"] .mob-tab.active{color:#fff!important;}
    [data-theme="cloud-ui"] .mob-tab.active svg{color:#c9b8ff;}
    [data-theme="neumorphic"] .mob-tab.active{color:#1d5cff!important;}
    [data-theme="neumorphic"] .mob-tab.active svg{color:#1d5cff;}

    html[data-ui-mode="simple"] .mob-tab.mob-tab-adv{
      flex:0 0 0!important;max-width:0!important;padding-left:0!important;padding-right:0!important;
      opacity:0!important;transform:scale(.75)!important;pointer-events:none!important;
    }

    .mob-tab-ico-wrap{position:relative;display:inline-grid;place-items:center;}
    .mob-tab-badge{
      position:absolute;top:-5px;right:-10px;min-width:16px;height:16px;padding:0 4px;
      border-radius:999px;background:var(--amber);color:#111;
      font-size:.62rem;font-weight:800;display:inline-grid;place-items:center;
      box-shadow:0 2px 6px rgba(0,0,0,.3);
    }
  }
  /* === END MOBILE LIQUID GLASS DOCK === */


  /* === TEMA LIQUID GLASS === */
  :root{
    --ios-fluid:cubic-bezier(0.32, 0.72, 0, 1);
    --ios-spring:cubic-bezier(0.22, 1.32, 0.36, 1);
    --ios-tap:cubic-bezier(0.2, 0.9, 0.3, 1.18);
    --view-shift:22px;
  }

  /* Fisica animazioni iOS globale */
  @keyframes iosViewSlideIn{
    0%{opacity:0;transform:translate3d(var(--view-shift),6px,0) scale(0.986);filter:blur(5px);}
    100%{opacity:1;transform:translate3d(0,0,0) scale(1);filter:blur(0);}
  }
  @keyframes iosCardPop{
    0%{opacity:0;transform:translate3d(0,14px,0) scale(0.975);}
    100%{opacity:1;transform:translate3d(0,0,0) scale(1);}
  }
  .view{
    transition:opacity .17s var(--ios-fluid), transform .17s var(--ios-fluid), filter .17s var(--ios-fluid)!important;
  }
  .view.active{animation:iosViewSlideIn .44s var(--ios-fluid) both!important;}
  .view.view-leaving{
    opacity:0!important;
    transform:translate3d(calc(var(--view-shift) * -0.55),0,0) scale(0.988)!important;
    filter:blur(4px)!important;
  }
  .card.mac-enter{animation:iosCardPop .46s var(--ios-spring) both!important;}

  /* Feedback tattile iOS su pulsanti e switch */
  button,.btn,.nav-btn{
    transition:transform .28s var(--ios-tap), box-shadow .28s var(--ios-fluid), background .24s var(--ios-fluid), border-color .24s, color .2s!important;
  }
  button:not(:disabled):active,.btn:active{transform:scale(0.93)!important;}
  .switch .slider{transition:all .36s var(--ios-spring)!important;}
  .switch .slider:before{transition:transform .38s var(--ios-spring), width .22s var(--ios-fluid), background .24s!important;}
  .switch:active .slider:before{width:23px;}
  .switch:active input:checked + .slider:before{transform:translateX(15px);}
  .mode-thumb{transition:transform .44s var(--ios-spring), background .3s var(--ios-fluid), box-shadow .3s!important;}
  .mac-modal-backdrop{transition:opacity .3s var(--ios-fluid)!important;}
  .mac-modal{transform:translateY(28px) scale(0.92)!important;transition:transform .44s var(--ios-spring)!important;}
  .mac-modal-backdrop.open .mac-modal{transform:translateY(0) scale(1)!important;}
  .pwr-popover{transition:opacity .24s var(--ios-fluid), transform .36s var(--ios-spring)!important;}
  .toast{transition:opacity .26s var(--ios-fluid), transform .42s var(--ios-spring)!important;}

  /* Lente scorrevole nella topbar desktop */
  .nav{position:relative;}
  .nav-btn{position:relative;z-index:1;}
  .desk-nav-pill{
    position:absolute;top:0;bottom:0;left:0;width:0;border-radius:999px;
    pointer-events:none;z-index:0;opacity:0;
    transition:transform .44s var(--ios-spring), width .44s var(--ios-spring), opacity .24s var(--ios-fluid), box-shadow .3s;
  }
  .desk-nav-pill.is-gliding{filter:brightness(1.12);}
  .mob-tab-ind{
    transition:transform .44s var(--ios-spring), width .44s var(--ios-spring), opacity .24s var(--ios-fluid), filter .2s!important;
  }
  .mob-tab-ind.is-gliding{filter:brightness(1.18);}

  /* === LOOK ULTRA LIQUID GLASS · PAPERLESS EMERALD === */
  html[data-theme="liquid-glass"]{
    --bg:#050b08;--panel:rgba(255,255,255,.07);--panel-glass:rgba(255,255,255,.07);
    --card:rgba(255,255,255,.065);--card2:rgba(10,24,17,.48);--input-bg:rgba(5,12,8,.56);
    --bd:rgba(255,255,255,.17);--bd2:rgba(167,243,208,.30);
    --fg:#f2fbf5;--muted:#a3bfb0;--dim:#6a8576;
    --p:#22c55e;--p-dark:#15803d;--p-glow:rgba(34,197,94,.46);--bg-glow:rgba(34,197,94,.22);
    --amber:#fbbf24;--cyan:#14b8a6;--err:#f87171;
    --tag-ok-bg:rgba(34,197,94,.20);--tag-ok-fg:#dcfce7;--tag-ok-bd:rgba(134,239,172,.46);
    --tag-warn-bg:rgba(251,191,36,.18);--tag-warn-fg:#fef08a;--tag-warn-bd:rgba(253,224,71,.42);
    --tag-err-bg:rgba(248,113,113,.18);--tag-err-fg:#fee2e2;--tag-err-bd:rgba(252,165,165,.44);
    --tag-cyan-bg:rgba(20,184,166,.20);--tag-cyan-fg:#99f6e4;--tag-cyan-bd:rgba(94,234,212,.44);
    --r:26px;--r-sm:14px;
    --lg-card-bg:
      linear-gradient(155deg,rgba(255,255,255,.14) 0%,rgba(255,255,255,.045) 42%,rgba(10,28,18,.38) 100%),
      rgba(8,22,14,.34);
    --lg-bar-bg:
      linear-gradient(180deg,rgba(255,255,255,.17) 0%,rgba(255,255,255,.05) 55%,rgba(10,26,17,.38) 100%),
      rgba(8,22,14,.36);
    --lg-grad:linear-gradient(135deg,#22c55e 0%,#15803d 100%);
    --lg-shadow:
      0 18px 44px rgba(2,12,7,.50),
      inset 0 1.5px 0 rgba(255,255,255,.42),
      inset 1px 0 0 rgba(255,255,255,.14),
      inset 0 -1px 0 rgba(134,239,172,.22);
    background:#050b08;
    color-scheme:dark;
  }
  [data-theme="liquid-glass"] body{background:transparent;position:relative;}

  /* Luci ambientali smeraldo/teal vive dietro al vetro */
  [data-theme="liquid-glass"] body::before,
  [data-theme="liquid-glass"] body::after{
    content:"";position:fixed;inset:-18%;z-index:0;pointer-events:none;will-change:transform;
  }
  [data-theme="liquid-glass"] body::before{
    background:
      radial-gradient(620px 460px at 14% 14%,rgba(34,197,94,.38),transparent 60%),
      radial-gradient(660px 500px at 86% 18%,rgba(20,184,166,.34),transparent 62%),
      radial-gradient(540px 440px at 50% 88%,rgba(21,128,61,.36),transparent 62%),
      #050b08;
    animation:lgOrbA 22s ease-in-out infinite alternate;
  }
  [data-theme="liquid-glass"] body::after{
    background:
      radial-gradient(460px 380px at 78% 72%,rgba(16,185,129,.26),transparent 60%),
      radial-gradient(420px 340px at 22% 76%,rgba(74,222,128,.22),transparent 60%);
    animation:lgOrbB 28s ease-in-out infinite alternate;
  }
  @keyframes lgOrbA{
    0%{transform:translate3d(0,0,0) scale(1);}
    100%{transform:translate3d(2.5%,-2%,0) scale(1.06);}
  }
  @keyframes lgOrbB{
    0%{transform:translate3d(0,0,0) scale(1.03);}
    100%{transform:translate3d(-2.8%,2.2%,0) scale(0.97);}
  }
  [data-theme="liquid-glass"] .main{position:relative;z-index:1;}

  /* Topbar capsula Liquid Glass */
  [data-theme="liquid-glass"] .sidebar{
    background:var(--lg-bar-bg);
    backdrop-filter:blur(36px) saturate(215%) brightness(1.08);
    -webkit-backdrop-filter:blur(36px) saturate(215%) brightness(1.08);
    border:1px solid rgba(255,255,255,.24);
    box-shadow:
      0 16px 42px rgba(2,12,7,.50),
      inset 0 1.5px 0 rgba(255,255,255,.50),
      inset 0 -1px 0 rgba(134,239,172,.22);
  }
  @media(min-width:861px){
    [data-theme="liquid-glass"] .sidebar{
      top:12px;width:calc(100% - 36px);max-width:1240px;margin:12px auto 0;
      border-radius:30px;padding:8px 18px;
    }
  }
  [data-theme="liquid-glass"] .logo{
    background:var(--lg-grad);
    box-shadow:0 6px 24px rgba(34,197,94,.48), inset 0 1.5px 0 rgba(255,255,255,.55);
    color:#fff;
  }
  [data-theme="liquid-glass"] .nav-btn{color:#bdd4c6;}
  [data-theme="liquid-glass"] .nav-btn:hover{background:rgba(255,255,255,.10);color:#fff;}
  [data-theme="liquid-glass"] .nav.has-desk-pill .nav-btn.active{
    background:transparent!important;border-color:transparent!important;box-shadow:none!important;color:#fff!important;
  }
  [data-theme="liquid-glass"] .nav-btn.active,
  [data-theme="liquid-glass"] .desk-nav-pill{
    background:linear-gradient(180deg,rgba(255,255,255,.26) 0%,rgba(255,255,255,.09) 55%,rgba(34,197,94,.24) 100%);
    border:1px solid rgba(187,247,208,.42);color:#fff!important;
    box-shadow:
      0 8px 22px rgba(21,128,61,.32),
      inset 0 1.5px 0 rgba(255,255,255,.62),
      inset 0 -1px 0 rgba(134,239,172,.38);
  }
  [data-theme="liquid-glass"] .nav-btn.active svg{color:#dcfce7;}

  [data-theme="liquid-glass"] .mode-toggle{
    background:rgba(6,16,11,.38);
    backdrop-filter:blur(20px);-webkit-backdrop-filter:blur(20px);
    border:1px solid rgba(255,255,255,.22);
    box-shadow:inset 0 2px 6px rgba(0,0,0,.32), inset 0 1px 0 rgba(255,255,255,.16);
  }
  [data-theme="liquid-glass"] .mode-thumb{
    background:linear-gradient(180deg,rgba(255,255,255,.96) 0%,rgba(220,252,231,.88) 100%);
    box-shadow:0 4px 14px rgba(0,0,0,.32), inset 0 1px 0 #fff;
  }
  [data-theme="liquid-glass"] .mode-toggle button.active{color:#062012!important;}

  /* Card, KPI e Footer in vetro ultra traslucido + riflesso speculare dinamico */
  [data-theme="liquid-glass"] .card,
  [data-theme="liquid-glass"] .kpi,
  [data-theme="liquid-glass"] .prog-banner,
  [data-theme="liquid-glass"] .sys-footer{
    background:var(--lg-card-bg);
    backdrop-filter:blur(32px) saturate(210%) brightness(1.06);
    -webkit-backdrop-filter:blur(32px) saturate(210%) brightness(1.06);
    border:1px solid rgba(255,255,255,.20);
    box-shadow:var(--lg-shadow);
    position:relative;
  }
  [data-theme="liquid-glass"] .card,
  [data-theme="liquid-glass"] .kpi{
    background-image:
      radial-gradient(280px circle at var(--mx, 20%) var(--my, 0%), rgba(255,255,255,.13), transparent 65%),
      linear-gradient(155deg,rgba(255,255,255,.15) 0%,rgba(255,255,255,.04) 44%,rgba(10,28,18,.38) 100%);
  }
  [data-theme="liquid-glass"] .console-card{
    border-color:rgba(187,247,208,.30);
  }
  [data-theme="liquid-glass"] .card:hover,
  [data-theme="liquid-glass"] .kpi:hover{
    border-color:rgba(187,247,208,.42);
    box-shadow:
      0 22px 50px rgba(2,12,7,.56),
      inset 0 1.5px 0 rgba(255,255,255,.52),
      inset 0 -1px 0 rgba(134,239,172,.30);
  }
  [data-theme="liquid-glass"] .kpi-ico{
    background:rgba(34,197,94,.16);border-color:rgba(134,239,172,.34);color:#86efac;
    box-shadow:inset 0 1px 0 rgba(255,255,255,.42);
  }

  /* Controlli interni in vetro leggibile */
  [data-theme="liquid-glass"] button:not(.primary):not(.nav-btn):not(.danger):not(.amber):not(.cyan),
  [data-theme="liquid-glass"] .btn:not(.primary){
    background:linear-gradient(180deg,rgba(255,255,255,.17) 0%,rgba(255,255,255,.07) 100%);
    color:#f2fbf5;border:1px solid rgba(255,255,255,.24);
    box-shadow:0 4px 14px rgba(0,0,0,.22), inset 0 1px 0 rgba(255,255,255,.36);
  }
  [data-theme="liquid-glass"] button:not(.primary):not(.nav-btn):hover:not(:disabled),
  [data-theme="liquid-glass"] .btn:not(.primary):hover{
    background:linear-gradient(180deg,rgba(255,255,255,.25) 0%,rgba(34,197,94,.14) 100%);
    border-color:rgba(187,247,208,.46);
  }
  [data-theme="liquid-glass"] button.primary{
    background:var(--lg-grad);color:#fff!important;
    border:1px solid rgba(187,247,208,.42);
    box-shadow:0 8px 26px rgba(21,128,61,.48), inset 0 1.5px 0 rgba(255,255,255,.52);
  }
  [data-theme="liquid-glass"] select,
  [data-theme="liquid-glass"] input[type=text],
  [data-theme="liquid-glass"] input[type=number],
  [data-theme="liquid-glass"] input[type=password],
  [data-theme="liquid-glass"] textarea{
    background:rgba(5,13,9,.54)!important;color:#f2fbf5!important;
    border:1px solid rgba(255,255,255,.20)!important;
    box-shadow:inset 0 2px 6px rgba(0,0,0,.28), inset 0 -1px 0 rgba(255,255,255,.10);
  }
  [data-theme="liquid-glass"] select:focus,
  [data-theme="liquid-glass"] input:focus,
  [data-theme="liquid-glass"] textarea:focus{
    border-color:#4ade80!important;box-shadow:0 0 0 3px rgba(34,197,94,.32)!important;
  }
  [data-theme="liquid-glass"] .theme-box select{
    background:rgba(255,255,255,.13)!important;border:1px solid rgba(255,255,255,.26)!important;
    box-shadow:inset 0 1px 0 rgba(255,255,255,.34);
  }
  [data-theme="liquid-glass"] .batch-panel,
  [data-theme="liquid-glass"] .trig-box,
  [data-theme="liquid-glass"] .gpio-card,
  [data-theme="liquid-glass"] .thumb,
  [data-theme="liquid-glass"] .id-live{
    background:rgba(7,19,12,.44);border:1px solid rgba(255,255,255,.17);
    box-shadow:inset 0 1px 0 rgba(255,255,255,.16);
  }
  [data-theme="liquid-glass"] .batch-panel{
    border-color:rgba(134,239,172,.40);
    background:linear-gradient(155deg,rgba(34,197,94,.16) 0%,rgba(7,19,12,.50) 100%);
  }
  [data-theme="liquid-glass"] .gpio-row,
  [data-theme="liquid-glass"] .preview-box,
  [data-theme="liquid-glass"] .log-box{
    background:rgba(5,12,8,.52);border-color:rgba(255,255,255,.15);
  }
  [data-theme="liquid-glass"] .lamp-timer-pill{
    background:rgba(255,255,255,.10);border:1px solid rgba(255,255,255,.22);
    box-shadow:inset 0 1px 0 rgba(255,255,255,.30);
  }
  [data-theme="liquid-glass"] .switch .slider{
    background:rgba(6,16,11,.58);border-color:rgba(255,255,255,.24);
  }
  [data-theme="liquid-glass"] .switch input:checked + .slider{
    background:var(--lg-grad);box-shadow:0 0 18px rgba(34,197,94,.52), inset 0 1px 0 rgba(255,255,255,.42);
  }
  [data-theme="liquid-glass"] .track{background:rgba(5,13,9,.55);border:1px solid rgba(255,255,255,.15);}
  [data-theme="liquid-glass"] .fill{background:linear-gradient(90deg,#15803d,#22c55e,#86efac);}

  [data-theme="liquid-glass"] .mac-modal,
  [data-theme="liquid-glass"] .pwr-popover,
  [data-theme="liquid-glass"] .toast{
    background:linear-gradient(160deg,rgba(255,255,255,.18) 0%,rgba(10,28,18,.70) 100%);
    backdrop-filter:blur(36px) saturate(220%) brightness(1.08);
    -webkit-backdrop-filter:blur(36px) saturate(220%) brightness(1.08);
    border:1px solid rgba(187,247,208,.28);
    box-shadow:0 28px 64px rgba(2,12,7,.64), inset 0 1.5px 0 rgba(255,255,255,.46);
  }
  [data-theme="liquid-glass"] .pwr-pop-item:hover{background:rgba(34,197,94,.20)!important;color:#fff!important;}

  /* Mobile Liquid Glass Dock verde Paperless */
  [data-theme="liquid-glass"] .lg-glass{
    background:linear-gradient(180deg,rgba(255,255,255,.20) 0%,rgba(255,255,255,.07) 48%,rgba(8,24,15,.48) 100%);
    backdrop-filter:blur(34px) saturate(220%) brightness(1.1);
    -webkit-backdrop-filter:blur(34px) saturate(220%) brightness(1.1);
    border-color:rgba(187,247,208,.34);
    box-shadow:
      0 18px 42px rgba(2,12,7,.58),
      inset 0 1.5px 0 rgba(255,255,255,.60),
      inset 0 -1px 0 rgba(134,239,172,.28);
  }
  [data-theme="liquid-glass"] .mob-tab-ind{
    background:linear-gradient(180deg,rgba(255,255,255,.32) 0%,rgba(34,197,94,.26) 100%);
    border-color:rgba(187,247,208,.52);
    box-shadow:inset 0 1.5px 0 rgba(255,255,255,.70), 0 6px 18px rgba(34,197,94,.34);
  }
  [data-theme="liquid-glass"] .mob-tab.active{color:#fff!important;}
  [data-theme="liquid-glass"] .mob-tab.active svg{color:#dcfce7;}
  [data-theme="liquid-glass"] svg line{stroke:rgba(255,255,255,.14);}
  [data-theme="liquid-glass"] svg text{fill:#a3bfb0;}
  /* === END TEMA LIQUID GLASS === */


  /* === DYNAMIC ACCENT & FLUID TRANSITIONS === */
  :root{
    --ac-1:#22c55e;--ac-2:#15803d;--ac-light:#86efac;
    --ac-rgb:34,197,94;--ac-2-rgb:21,128,61;--ac-fg:#ffffff;
  }

  /* Transizioni fluide globali su colori, superfici, ombre e vetro */
  html.ui-morphing *, html.ui-morphing *::before, html.ui-morphing *::after{
    transition:
      background .42s var(--ios-fluid),
      background-color .42s var(--ios-fluid),
      border-color .38s var(--ios-fluid),
      color .32s var(--ios-fluid),
      box-shadow .42s var(--ios-fluid),
      fill .32s var(--ios-fluid),
      stroke .32s var(--ios-fluid)!important;
  }
  .card, .kpi, .sidebar, .sys-footer, .prog-banner, .lamp-timer-pill, .lg-glass, .batch-panel, .mac-modal, .pwr-popover, .accent-popover, .toast{
    transition:
      transform .36s var(--ios-fluid),
      background .38s var(--ios-fluid),
      background-color .38s var(--ios-fluid),
      border-color .34s var(--ios-fluid),
      box-shadow .38s var(--ios-fluid),
      opacity .28s var(--ios-fluid)!important;
  }

  /* Mappatura universale del colore scelto su tutti i temi */
  html[data-accent-custom="1"]{
    --p:var(--ac-1);
    --p-dark:var(--ac-2);
    --p-glow:rgba(var(--ac-rgb),.36);
    --bg-glow:rgba(var(--ac-rgb),.18);
    --tag-ok-bg:rgba(var(--ac-rgb),.18);
    --tag-ok-fg:var(--ac-light);
    --tag-ok-bd:rgba(var(--ac-rgb),.42);
    --lg-grad:linear-gradient(135deg,var(--ac-1) 0%,var(--ac-2) 100%);
    --cloud-grad:linear-gradient(135deg,var(--ac-1) 0%,var(--ac-2) 100%);
    --neu-grad:linear-gradient(135deg,var(--ac-1) 0%,var(--ac-2) 100%);
  }

  /* Paperless Dark con colore personalizzato */
  html[data-accent-custom="1"][data-theme="paperless-dark"] button.primary,
  html[data-accent-custom="1"][data-theme="paperless-dark"] .logo,
  html[data-accent-custom="1"][data-theme="paperless-dark"] .mode-thumb{
    background:linear-gradient(135deg,var(--ac-1),var(--ac-2))!important;
    color:var(--ac-fg)!important;
    box-shadow:0 6px 18px rgba(var(--ac-rgb),.34)!important;
  }
  html[data-accent-custom="1"][data-theme="paperless-dark"] .mode-toggle button.active{color:var(--ac-fg)!important;}
  html[data-accent-custom="1"][data-theme="paperless-dark"] .switch input:checked + .slider{background:var(--ac-1)!important;}
  html[data-accent-custom="1"][data-theme="paperless-dark"] .mob-tab-ind{
    background:rgba(var(--ac-rgb),.22)!important;border-color:rgba(var(--ac-rgb),.40)!important;
  }

  /* Soft UI con colore personalizzato */
  html[data-accent-custom="1"][data-theme="neumorphic"]{
    --tag-ok-bg:rgba(var(--ac-rgb),.14);--tag-ok-fg:var(--ac-2);--tag-ok-bd:rgba(var(--ac-rgb),.34);
  }
  html[data-accent-custom="1"][data-theme="neumorphic"] .logo,
  html[data-accent-custom="1"][data-theme="neumorphic"] .logo svg,
  html[data-accent-custom="1"][data-theme="neumorphic"] .nav-btn:hover,
  html[data-accent-custom="1"][data-theme="neumorphic"] .nav-btn.active,
  html[data-accent-custom="1"][data-theme="neumorphic"] .mob-tab.active,
  html[data-accent-custom="1"][data-theme="neumorphic"] .mob-tab.active svg{
    color:var(--ac-1)!important;stroke:var(--ac-1);
  }
  html[data-accent-custom="1"][data-theme="neumorphic"] button.primary,
  html[data-accent-custom="1"][data-theme="neumorphic"] .mode-thumb,
  html[data-accent-custom="1"][data-theme="neumorphic"] .switch input:checked + .slider{
    background:linear-gradient(135deg,var(--ac-1),var(--ac-2))!important;
    box-shadow:4px 6px 14px rgba(var(--ac-rgb),.32)!important;
  }
  html[data-accent-custom="1"][data-theme="neumorphic"] button.primary,
  html[data-accent-custom="1"][data-theme="neumorphic"] .mode-toggle button.active{color:var(--ac-fg)!important;}

  /* Cloud UI con colore personalizzato */
  html[data-accent-custom="1"][data-theme="cloud-ui"] body{
    background:
      radial-gradient(760px 460px at 10% -8%,rgba(var(--ac-rgb),.24),transparent 60%),
      radial-gradient(640px 400px at 90% 0%,rgba(var(--ac-2-rgb),.18),transparent 58%),
      #0c0b12;
  }
  html[data-accent-custom="1"][data-theme="cloud-ui"] .console-card{
    background:
      radial-gradient(420px 220px at 0% 0%,rgba(var(--ac-rgb),.18),transparent 68%),
      var(--cloud-card);
    border-color:rgba(var(--ac-rgb),.26);
  }
  html[data-accent-custom="1"][data-theme="cloud-ui"] .nav-btn.active,
  html[data-accent-custom="1"][data-theme="cloud-ui"] button.primary,
  html[data-accent-custom="1"][data-theme="cloud-ui"] .logo,
  html[data-accent-custom="1"][data-theme="cloud-ui"] .switch input:checked + .slider{
    background:linear-gradient(135deg,var(--ac-1),var(--ac-2))!important;
    color:var(--ac-fg)!important;
    box-shadow:0 8px 22px rgba(var(--ac-rgb),.42), inset 0 1px 0 rgba(255,255,255,.24)!important;
  }
  html[data-accent-custom="1"][data-theme="cloud-ui"] .kpi-ico{
    background:rgba(var(--ac-rgb),.16);border-color:rgba(var(--ac-rgb),.32);color:var(--ac-light);
  }
  html[data-accent-custom="1"][data-theme="cloud-ui"] .card:hover,
  html[data-accent-custom="1"][data-theme="cloud-ui"] .kpi:hover{
    border-color:rgba(var(--ac-rgb),.38);
  }
  html[data-accent-custom="1"][data-theme="cloud-ui"] .fill{
    background:linear-gradient(90deg,var(--ac-2),var(--ac-1),var(--ac-light));
  }
  html[data-accent-custom="1"][data-theme="cloud-ui"] .mob-tab-ind{
    background:linear-gradient(135deg,rgba(var(--ac-rgb),.32),rgba(var(--ac-2-rgb),.24))!important;
    border-color:rgba(var(--ac-rgb),.48)!important;
    box-shadow:inset 0 1px 0 rgba(255,255,255,.28), 0 4px 14px rgba(var(--ac-rgb),.30)!important;
  }
  html[data-accent-custom="1"][data-theme="cloud-ui"] .mob-tab.active svg{color:var(--ac-light)!important;}

  /* Liquid Glass con colore personalizzato (incluse luci ambientali dietro il vetro) */
  html[data-accent-custom="1"][data-theme="liquid-glass"] body::before{
    background:
      radial-gradient(620px 460px at 14% 14%,rgba(var(--ac-rgb),.42),transparent 60%),
      radial-gradient(660px 500px at 86% 18%,rgba(var(--ac-2-rgb),.42),transparent 62%),
      radial-gradient(540px 440px at 50% 88%,rgba(var(--ac-rgb),.30),transparent 62%),
      #06090e;
  }
  html[data-accent-custom="1"][data-theme="liquid-glass"] body::after{
    background:
      radial-gradient(460px 380px at 78% 72%,rgba(var(--ac-rgb),.26),transparent 60%),
      radial-gradient(420px 340px at 22% 76%,rgba(var(--ac-2-rgb),.26),transparent 60%);
  }
  html[data-accent-custom="1"][data-theme="liquid-glass"] .desk-nav-pill,
  html[data-accent-custom="1"][data-theme="liquid-glass"] .nav-btn.active{
    background:linear-gradient(180deg,rgba(255,255,255,.26) 0%,rgba(255,255,255,.09) 55%,rgba(var(--ac-rgb),.26) 100%)!important;
    border-color:rgba(var(--ac-rgb),.52)!important;
    box-shadow:0 8px 22px rgba(var(--ac-rgb),.30), inset 0 1.5px 0 rgba(255,255,255,.62), inset 0 -1px 0 rgba(var(--ac-rgb),.40)!important;
  }
  html[data-accent-custom="1"][data-theme="liquid-glass"] .nav-btn.active svg{color:var(--ac-light)!important;}
  html[data-accent-custom="1"][data-theme="liquid-glass"] .logo,
  html[data-accent-custom="1"][data-theme="liquid-glass"] button.primary,
  html[data-accent-custom="1"][data-theme="liquid-glass"] .switch input:checked + .slider{
    background:linear-gradient(135deg,var(--ac-1),var(--ac-2))!important;
    color:var(--ac-fg)!important;
    box-shadow:0 8px 24px rgba(var(--ac-rgb),.46), inset 0 1.5px 0 rgba(255,255,255,.52)!important;
  }
  html[data-accent-custom="1"][data-theme="liquid-glass"] .kpi-ico{
    background:rgba(var(--ac-rgb),.18);border-color:rgba(var(--ac-rgb),.36);color:var(--ac-light);
  }
  html[data-accent-custom="1"][data-theme="liquid-glass"] .console-card,
  html[data-accent-custom="1"][data-theme="liquid-glass"] .card:hover,
  html[data-accent-custom="1"][data-theme="liquid-glass"] .kpi:hover{
    border-color:rgba(var(--ac-rgb),.38);
  }
  html[data-accent-custom="1"][data-theme="liquid-glass"] .batch-panel{
    border-color:rgba(var(--ac-rgb),.42);
    background:linear-gradient(155deg,rgba(var(--ac-rgb),.18) 0%,rgba(8,14,22,.50) 100%);
  }
  html[data-accent-custom="1"][data-theme="liquid-glass"] .fill{
    background:linear-gradient(90deg,var(--ac-2),var(--ac-1),var(--ac-light));
  }
  html[data-accent-custom="1"][data-theme="liquid-glass"] .lg-glass{
    border-color:rgba(var(--ac-rgb),.32);
    box-shadow:0 18px 42px rgba(2,8,16,.58), inset 0 1.5px 0 rgba(255,255,255,.58), inset 0 -1px 0 rgba(var(--ac-rgb),.32);
  }
  html[data-accent-custom="1"][data-theme="liquid-glass"] .mob-tab-ind{
    background:linear-gradient(180deg,rgba(255,255,255,.32) 0%,rgba(var(--ac-rgb),.28) 100%)!important;
    border-color:rgba(var(--ac-rgb),.54)!important;
    box-shadow:inset 0 1.5px 0 rgba(255,255,255,.70), 0 6px 18px rgba(var(--ac-rgb),.36)!important;
  }
  html[data-accent-custom="1"][data-theme="liquid-glass"] .mob-tab.active svg{color:var(--ac-light)!important;}

  /* === PULSANTE COLORE & POPOVER STILE IOS === */
  .accent-menu-wrap{position:relative;display:inline-flex;align-items:center;}
  .accent-trigger{
    display:inline-flex;align-items:center;gap:8px;
    height:38px;min-height:38px!important;padding:0 13px!important;border-radius:999px!important;
    font-size:.79rem!important;font-weight:700!important;white-space:nowrap;
  }
  .accent-dot{
    width:15px;height:15px;border-radius:50%;flex-shrink:0;
    background:linear-gradient(135deg,var(--ac-1),var(--ac-2));
    border:1.5px solid rgba(255,255,255,.65);
    box-shadow:0 0 10px rgba(var(--ac-rgb),.55);
    transition:background .32s var(--ios-fluid), box-shadow .32s var(--ios-fluid), transform .28s var(--ios-spring);
  }
  .accent-trigger:hover .accent-dot{transform:scale(1.14);}

  .accent-popover{
    position:absolute;right:0;bottom:calc(100% + 10px);z-index:170;
    width:242px;padding:12px;border-radius:20px;
    background:var(--card);border:1px solid var(--bd2);
    box-shadow:0 20px 48px rgba(0,0,0,.44);
    opacity:0;transform:translateY(10px) scale(.92);pointer-events:none;
    transform-origin:bottom right;
    transition:opacity .24s var(--ios-fluid), transform .36s var(--ios-spring)!important;
  }
  .accent-popover.open{opacity:1;transform:translateY(0) scale(1);pointer-events:auto;}
  .accent-pop-title{
    font-size:.72rem;font-weight:800;text-transform:uppercase;letter-spacing:.06em;
    color:var(--muted);margin-bottom:10px;padding:0 2px;
  }
  .accent-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-bottom:11px;}
  .swatch-btn{
    width:100%;aspect-ratio:1/1;min-height:40px!important;padding:0!important;
    border-radius:14px!important;border:2px solid transparent!important;
    display:grid;place-items:center;position:relative;cursor:pointer;
    box-shadow:0 4px 12px rgba(0,0,0,.22), inset 0 1px 0 rgba(255,255,255,.42)!important;
    transition:transform .28s var(--ios-spring), border-color .22s, box-shadow .24s!important;
  }
  .swatch-btn:hover{transform:scale(1.08)!important;}
  .swatch-btn:active{transform:scale(0.92)!important;}
  .swatch-btn.active{
    border-color:#fff!important;
    box-shadow:0 0 0 3px rgba(var(--ac-rgb),.45), 0 6px 16px rgba(0,0,0,.30)!important;
  }
  .swatch-btn.active::after{
    content:"✓";color:#fff;font-size:.9rem;font-weight:900;text-shadow:0 1px 4px rgba(0,0,0,.45);
  }
  .accent-custom-row{
    display:flex;align-items:center;justify-content:space-between;gap:8px;
    padding-top:10px;border-top:1px solid var(--bd);
  }
  .accent-custom-btn{
    position:relative;display:inline-flex;align-items:center;gap:8px;cursor:pointer;
    padding:7px 11px;border-radius:999px;background:var(--card2);border:1px solid var(--bd2);
    font-size:.77rem;font-weight:700;color:var(--fg);overflow:hidden;
    transition:transform .24s var(--ios-spring), border-color .2s;
  }
  .accent-custom-btn:active{transform:scale(.95);}
  .accent-custom-btn input[type=color]{
    position:absolute;inset:0;opacity:0;width:100%;height:100%;cursor:pointer;
  }
  .accent-custom-wheel{
    width:15px;height:15px;border-radius:50%;flex-shrink:0;
    background:conic-gradient(#ef4444,#f59e0b,#22c55e,#06b6d4,#3b82f6,#a855f7,#ec4899,#ef4444);
    border:1px solid rgba(255,255,255,.5);
  }
  .accent-hex{
    font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.74rem;
    font-weight:700;color:var(--muted);
  }

  [data-theme="neumorphic"] .accent-popover{
    background:#d5dde8;border:1px solid rgba(235,241,250,.76);box-shadow:var(--neu-out), 0 18px 36px rgba(100,116,139,.28);
  }
  [data-theme="cloud-ui"] .accent-popover{
    background:#181625;border:1px solid rgba(255,255,255,.14);box-shadow:0 22px 48px rgba(0,0,0,.64);
  }
  [data-theme="liquid-glass"] .accent-popover{
    background:linear-gradient(160deg,rgba(255,255,255,.18) 0%,rgba(12,20,34,.74) 100%);
    backdrop-filter:blur(36px) saturate(220%);-webkit-backdrop-filter:blur(36px) saturate(220%);
    border:1px solid rgba(255,255,255,.30);
    box-shadow:0 26px 60px rgba(2,8,18,.64), inset 0 1.5px 0 rgba(255,255,255,.46);
  }
  @media(max-width:560px){
    .accent-lbl{display:none;}
    .accent-trigger{width:38px;padding:0!important;justify-content:center;}
    .accent-popover{right:-44px;width:236px;}
  }
  /* === END DYNAMIC ACCENT & FLUID TRANSITIONS === */


  /* === FOOTER WIFI === */
  .sys-footer .footer-left{
    justify-self:start;display:inline-flex;align-items:center;gap:10px;min-width:0;
  }
  .footer-wifi{
    display:inline-flex;align-items:center;justify-content:center;gap:6px;
    padding:4px 10px 4px 8px;border-radius:999px;background:var(--card2);border:1px solid var(--bd);
    cursor:default;flex-shrink:0;max-width:165px;
    transition:border-color .3s var(--ios-fluid), background .3s var(--ios-fluid);
  }
  .wf-ssid{
    font-size:.73rem;font-weight:700;color:var(--fg);
    white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:115px;
  }
  .footer-wifi svg{flex-shrink:0;}
  .footer-wifi svg path, .footer-wifi svg circle{
    stroke:var(--dim);opacity:.30;
    transition:stroke .35s var(--ios-fluid), fill .35s var(--ios-fluid), opacity .35s var(--ios-fluid), filter .35s var(--ios-fluid);
  }
  .footer-wifi svg circle{fill:var(--dim);stroke:none;}

  /* 1 barra: rosso */
  .footer-wifi.lvl-1 .wf-dot{fill:#ef4444;opacity:1;}
  .footer-wifi.lvl-1 .wf-b1{stroke:#ef4444;opacity:1;filter:drop-shadow(0 0 4px rgba(239,68,68,.55));}

  /* 2 barre: giallo */
  .footer-wifi.lvl-2 .wf-dot{fill:#facc15;opacity:1;}
  .footer-wifi.lvl-2 .wf-b1,
  .footer-wifi.lvl-2 .wf-b2{stroke:#facc15;opacity:1;filter:drop-shadow(0 0 4px rgba(250,204,21,.48));}

  /* 3 barre: verde */
  .footer-wifi.lvl-3 .wf-dot{fill:#22c55e;opacity:1;}
  .footer-wifi.lvl-3 .wf-b1,
  .footer-wifi.lvl-3 .wf-b2,
  .footer-wifi.lvl-3 .wf-b3{stroke:#22c55e;opacity:1;filter:drop-shadow(0 0 5px rgba(34,197,94,.52));}

  [data-theme="neumorphic"] .footer-wifi{
    background:#cfd7e2;border:1px solid rgba(235,241,250,.58);box-shadow:var(--neu-in);
  }
  [data-theme="liquid-glass"] .footer-wifi{
    background:rgba(255,255,255,.10);border-color:rgba(255,255,255,.20);
  }
  @media(max-width:560px){
    .sys-footer .footer-left{flex:1 1 auto;gap:8px;}
    .wf-ssid{max-width:84px;font-size:.7rem;}
  }
  /* === END FOOTER WIFI === */

</style>
</head>
<body>
<!-- SIDEBAR -->
<aside class="sidebar" id="sidebar">
  <div class="brand">
    <div class="logo">
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="#052e16" stroke-width="2.4">
        <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>
        <polyline points="14 2 14 8 20 8"/><line x1="8" y1="13" x2="16" y2="13"/><line x1="8" y1="17" x2="13" y2="17"/>
      </svg>
    </div>
    <div class="brand-info">
      <div class="brand-title-row"><span class="brand-name">HP ScanJet 3400c</span><span class="dot" id="sideDot"></span></div>
      <div class="brand-sub" id="sideDev">Inizializzazione...</div>
    </div>
  </div>

  <nav class="nav">
    <button class="nav-btn active" onclick="go('dash',this)">
      <span class="nav-left"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/></svg>Dashboard</span>
    </button>
    <button class="nav-btn" onclick="go('queue',this)">
      <span class="nav-left"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="17 1 21 5 17 9"/><path d="M3 11V9a4 4 0 0 1 4-4h14"/><polyline points="7 23 3 19 7 15"/><path d="M21 13v2a4 4 0 0 1-4 4H3"/></svg>Coda Paperless</span>
      <span class="nav-badge warn" id="navQueueBadge" style="display:none">0</span>
    </button>
    <button class="nav-btn" onclick="go('gpio',this)">
      <span class="nav-left"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="7" width="20" height="10" rx="2"/><circle cx="7" cy="12" r="1.5"/><circle cx="12" cy="12" r="1.5"/><circle cx="17" cy="12" r="1.5"/></svg>Pulsanti &amp; Buzzer</span>
    </button>
    <button class="nav-btn" onclick="go('hw',this)">
      <span class="nav-left"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.85 1 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>Hardware &amp; Patch</span>
    </button>
    <button class="nav-btn" onclick="go('logs',this)">
      <span class="nav-left"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg>Telemetria &amp; Log</span>
    </button>
  </nav>

  <div class="side-foot">
    <div class="footer-left">
        <div class="footer-wifi lvl-0" id="footerWifi" title="Wi-Fi: --">
          <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round" aria-label="Segnale Wi-Fi">
            <path class="wf-b3" d="M1.42 9a16 16 0 0 1 21.16 0"/>
            <path class="wf-b2" d="M5 12.55a11 11 0 0 1 14.08 0"/>
            <path class="wf-b1" d="M8.53 16.11a6 6 0 0 1 6.95 0"/>
            <circle class="wf-dot" cx="12" cy="19.5" r="1.2"/>
          </svg>
          <span class="wf-ssid" id="footerWifiSsid">--</span>
        </div>
        <div class="muted" id="sideSys">Disco libero: --</div>
      </div>
      <div class="lamp-timer-pill" id="footerLampTimer" title="Countdown spegnimento automatico lampada CCFL">
        <span class="dot" id="fltDot"></span>
        <span class="flt-label" id="fltLabel">Lampada spenta</span>
        <strong class="flt-time" id="fltTime">--:--</strong>
        <span class="flt-bar"><span class="flt-fill" id="fltFill"></span></span>
      </div>
    <div class="footer-right">
      <!-- I18N_SELECT_START -->
      <div class="theme-box" id="langBox" data-no-i18n="1">
        <select id="sUiLang" aria-label="Language" title="Language / Lingua" onchange="onUiLangChange(this.value)">
          <option value="auto">Auto</option>
          <option value="en">EN</option>
          <option value="it">IT</option>
        </select>
      </div>
      <!-- I18N_SELECT_END -->
      <div class="theme-box">
        <select id="sUiTheme" aria-label="Tema" onchange="onUiThemeChange(this.value)">
            <option value="liquid-glass">Liquid Glass</option>
            <option value="cloud-ui">Cloud UI</option>
            <option value="neumorphic">Soft UI</option>
            <option value="paperless-dark">Paperless</option>
          </select>
      </div>
      <!-- ACCENT_START -->
      <div class="accent-menu-wrap" id="accentMenuWrap">
        <button type="button" class="accent-trigger" id="btnAccentMenu" aria-label="Scegli colore" title="Colore interfaccia" onclick="toggleAccentMenu(event)">
          <span class="accent-dot" id="accentTriggerDot"></span>
          <span class="accent-lbl" id="accentTriggerLbl">Colore</span>
        </button>
        <div class="accent-popover" id="accentPopover" onclick="event.stopPropagation()">
          <div class="accent-pop-title">Colore interfaccia</div>
          <div class="accent-grid" id="accentGrid"></div>
          <div class="accent-custom-row">
            <label class="accent-custom-btn" for="customAccentInput">
              <span class="accent-custom-wheel"></span>
              <span>Colore libero</span>
              <input id="customAccentInput" type="color" value="#22c55e" oninput="onCustomAccentInput(this.value)" onchange="onCustomAccentCommit(this.value)">
            </label>
            <span class="accent-hex" id="accentHexLbl">#22C55E</span>
          </div>
        </div>
      </div>
      <!-- ACCENT_END -->
      <div class="pwr-menu-wrap" id="pwrMenuWrap">
        <button type="button" class="icon-btn" id="btnPwrMenu" aria-label="Riavvia Raspberry Pi" title="Riavvia" onclick="togglePwrMenu(event)">
          <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M18.36 6.64a9 9 0 1 1-12.73 0"/><line x1="12" y1="2" x2="12" y2="12"/></svg>
        </button>
        <div class="pwr-popover" id="pwrPopover">
          <button type="button" class="pwr-pop-item" onclick="closePwrMenu();sysPower('reboot')">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
            <span>Riavvia</span>
          </button>
        </div>
      </div>
    </div>
  </div>
</aside>

<!-- MAIN -->
<div class="main" onclick="if(event.target.closest('.sidebar')===null)document.getElementById('sidebar').classList.remove('open')">
  <div class="content">
    <div id="errBanner" class="err-banner"></div>
    <div id="progBanner" class="prog-banner">
      <div class="prog-top">
        <span id="progPhase">Scansione...</span>
        <span id="progMeta">0.0s · 0%</span>
      </div>
      <div class="track"><div id="progBar" class="fill"></div></div>
    </div>

    <!-- VIEW 1: DASHBOARD -->
    <section id="v-dash" class="view active">
      <div class="page-head">
        <div>
          <h1>Dashboard Scanner</h1>
          <div class="sub" id="dashSub">ScanBox &middot; SANE Linux &middot; Paperless-ngx</div>
        </div>
        <div class="page-head-acts">
          <span id="topStatusTag" class="tag ok">Pronto</span>
          <span id="topSanedTag" class="tag cyan" style="display:none">saned Rete</span>
          <button id="warmBtn" class="sm act" onclick="callApi('/api/warmup')">Preriscalda</button>
          <button id="standbyBtn" class="sm amber act" onclick="callApi('/api/standby')" style="display:none">Spegni lampada</button>
        </div>
      </div>

      <div class="dash-main-grid">
        <div class="card console-card">
          <div class="card-h">
            <h2>Console Scansione Rapida</h2>
            <span class="tag" id="fastBadgeInfo">Driver stock</span>
          </div>

          <label class="fld">
            <span>Titolo documento (opzionale)</span>
            <input id="title" type="text" placeholder="Es. Fattura luce, Contratto... (vuoto = automatico)">
          </label>

          <div class="form-grid">
            <label class="fld"><span>Risoluzione</span>
              <select id="dpi">
                <option value="75">75 DPI (bozza)</option>
                <option value="150" selected>150 DPI (OCR veloce)</option>
                <option value="300">300 DPI (documenti HD)</option>
                <option value="600">600 DPI (alta def.)</option>
              </select>
            </label>
            <label class="fld"><span>Modalità</span>
              <select id="mode">
                <option value="Gray" selected>Scala di grigi</option>
                <option value="Color">Colore RGB</option>
                <option value="Lineart">Bianco/Nero</option>
              </select>
            </label>
            <label class="fld"><span>Area di scansione</span>
              <select id="paper" onchange="toggleCustomArea()">
                <option value="A4">A4 (210&times;290 mm)</option>
                <option value="A5">A5 (148&times;210 mm)</option>
                <option value="Receipt">Ricevuta (105&times;210 mm)</option>
                <option value="Full">Intero (220&times;297 mm)</option>
                <option value="Custom">Personalizzato</option>
              </select>
            </label>
          </div>

          <div id="customAreaRow" class="form-grid" style="display:none">
            <label class="fld"><span>Larghezza (mm)</span><input id="customW" type="number" min="20" max="220" value="210"></label>
            <label class="fld"><span>Altezza (mm)</span><input id="customH" type="number" min="20" max="297" value="290"></label>
          </div>

          <div class="scan-btn-grid">
            <button class="primary act" onclick="doScan('single_upload')">Scansiona &rarr; Paperless</button>
            <button class="act" onclick="doScan('single_download')">Scansiona &amp; Scarica PDF</button>
            <button id="btnCreateBatch" class="act" onclick="doScan('add_page')">Crea fascicolo</button>
          </div>

          <div id="dashBatchBox" class="batch-drawer">
            <div class="batch-drawer-inner">
              <div class="batch-panel">
                <div class="batch-panel-head">
                  <div style="display:flex;align-items:center;gap:8px">
                    <span class="dot ok"></span>
                    <strong>Fascicolo attivo &middot; <span id="batchCount">0</span> pag.</strong>
                  </div>
                  <button type="button" class="sm danger act" onclick="callApi('/api/batch/clear')">Annulla</button>
                </div>
                <div id="thumbs" class="thumbs dash-thumbs"></div>
                <div class="batch-panel-acts">
                  <button type="button" class="act" onclick="doScan('add_page')">+ Aggiungi pagina</button>
                  <button type="button" class="primary act" onclick="openBatchModal()">Chiudi fascicolo</button>
                </div>
              </div>
            </div>
          </div>
        </div>

        <div class="card preview-card">
          <div class="card-h">
            <h2>Ultima Anteprima</h2>
            <span class="muted" id="prevMeta">--</span>
          </div>
          <div class="preview-box" id="previewBox">
            <span class="muted">Nessuna anteprima in RAM.</span>
          </div>
        </div>
      </div>

      <div id="dashPdfBox" class="batch-drawer">
        <div class="batch-drawer-inner">
          <div class="card">
            <div class="card-h">
              <h2>Ultimi PDF generati</h2>
              <span class="muted">/dev/shm/scanbox/pdfs</span>
            </div>
            <div id="pdfList" class="muted">Nessun PDF generato in questa sessione.</div>
          </div>
        </div>
      </div>

      <div id="dashAdvSection" class="adv-collapse">
        <div class="adv-collapse-inner">
          <div class="dash-adv-stack">
            <!-- 5 KPI CARDS -->
      <div class="kpi-grid">
        <div class="kpi">
          <div class="kpi-top">
            <div class="kpi-ico"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/></svg></div>
            <span class="tag" id="tTemp">--°C</span>
          </div>
          <div class="kpi-label">CPU Sistema</div>
          <div class="kpi-val" id="kCpu">--%</div>
          <div class="kpi-prev" id="kLoad">Load -- · Up --</div>
        </div>

        <div class="kpi">
          <div class="kpi-top">
            <div class="kpi-ico"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M6 19v-3M10 19v-3M14 19v-3M18 19v-3M4 7h16v9H4z"/></svg></div>
            <span class="tag" id="tRamPct">--%</span>
          </div>
          <div class="kpi-label">Memoria RAM</div>
          <div class="kpi-val" id="kRam">--</div>
          <div class="kpi-prev" id="kShm">/dev/shm: --</div>
        </div>

        <div class="kpi">
          <div class="kpi-top">
            <div class="kpi-ico"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M5 12.55a11 11 0 0 1 14.08 0"/><path d="M8.53 16.11a6 6 0 0 1 6.95 0"/><line x1="12" y1="20" x2="12.01" y2="20"/></svg></div>
            <span class="tag ok" id="tWifiPct">--%</span>
          </div>
          <div class="kpi-label">Segnale Wi-Fi</div>
          <div class="kpi-val" id="kWifi">-- dBm</div>
          <div class="kpi-prev" id="kPaperless">Paperless: --</div>
        </div>

        <div class="kpi">
          <div class="kpi-top">
            <div class="kpi-ico"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/></svg></div>
            <span class="tag" id="tLampState">Spenta</span>
          </div>
          <div class="kpi-label">Tempo Medio (Caldo)</div>
          <div class="kpi-val" id="kWarmAvg">--s</div>
          <div class="kpi-prev" id="kColdAvg">A freddo: --s</div>
        </div>

        <div class="kpi">
          <div class="kpi-top">
            <div class="kpi-ico"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg></div>
            <span class="tag ok" id="tQueueStat">Coda 0</span>
          </div>
          <div class="kpi-label">Documenti Inviati</div>
          <div class="kpi-val" id="kUploads">0</div>
          <div class="kpi-prev" id="kPages">Totale: 0 pag. (0 oggi)</div>
        </div>
      </div>

            <div class="cols2">
              <div class="card">
                <div class="card-h">
                  <h2>Andamento Scansioni (Durata vs Peso)</h2>
                  <div style="display:flex;gap:10px;font-size:.74rem;color:var(--muted)">
                    <span><strong style="color:var(--p)">&#9679;</strong> Durata (s)</span>
                    <span><strong style="color:var(--amber)">&#9679;</strong> Dimensione (KB)</span>
                  </div>
                </div>
                <div id="trendBox" class="muted">Esegui almeno 2 scansioni per visualizzare il grafico a curve.</div>
              </div>

              <div class="card">
                <div class="card-h">
                  <h2>Ripartizione Modalità</h2>
                  <span class="muted">Storico locale</span>
                </div>
                <div id="donutBox" class="donut-wrap"></div>
              </div>
            </div>

            <div class="card">
                <div class="card-h">
                  <h2>Regolazione Rapida</h2>
                  <button class="sm primary" onclick="saveQuickSliders()">Applica</button>
                </div>
                <div class="cols3">
                  <div class="sim-row">
                    <div class="sim-head"><span>Qualità JPEG</span><strong id="qJpgVal">85%</strong></div>
                    <input id="qJpg" type="range" min="60" max="95" value="85" oninput="document.getElementById('qJpgVal').textContent=this.value+'%'">
                  </div>
                  <div class="sim-row">
                    <div class="sim-head"><span>Fast Warmup (patch niash)</span><strong id="qWarmVal">8s</strong></div>
                    <input id="qWarm" type="range" min="0" max="20" value="8" oninput="document.getElementById('qWarmVal').textContent=this.value+'s'">
                  </div>
                  <div class="sim-row">
                    <div class="sim-head"><span>Standby Lampada CCFL</span><strong id="qLampVal">10 min</strong></div>
                    <input id="qLamp" type="range" min="1" max="30" value="10" oninput="document.getElementById('qLampVal').textContent=this.value+' min'">
                  </div>
                </div>
              </div>
          </div>
        </div>
      </div>
    </section>

    <!-- VIEW 3: CODA PERSISTENTE PAPERLESS -->
    <section id="v-queue" class="view">
      <div class="page-head">
        <div>
          <h1>Coda Persistente Paperless-ngx</h1>
          <div class="sub">Se Paperless è offline, i PDF restano su SD e vengono reinviati e cancellati automaticamente al ripristino.</div>
        </div>
        <div style="display:flex;gap:8px">
          <button class="sm" onclick="testPaperless()">Test Paperless</button>
          <button class="sm primary" onclick="callApi('/api/queue/retry_all').then(()=>toast('Controllo coda avviato'))">Riprova coda ora</button>
        </div>
      </div>

      <div class="card">
        <div class="card-h">
          <h2>Documenti in attesa su SD (<span id="qCount">0</span>)</h2>
          <span class="muted" id="qUrlInfo">--</span>
        </div>
        <div id="queueList" class="muted">Nessun documento in attesa: tutti gli invii sono sincronizzati.</div>
      </div>
    </section>

    <!-- VIEW 4: PULSANTI GPIO & BUZZER -->
    <section id="v-gpio" class="view">
      <div class="page-head">
        <div>
          <h1>Mappatura Granulare Pulsanti GPIO &amp; Buzzer</h1>
          <div class="sub">Configura Click Breve e Pressione Lunga per ogni pulsante con DPI, colore, area e destinazione dedicati.</div>
        </div>
        <button class="primary" onclick="saveAllSettings()">Salva configurazione</button>
      </div>

      <div id="idCard" class="card">
        <div class="card-h" style="margin-bottom:0">
          <div>
            <h2 style="margin:0">Identifica Pulsanti Fisici</h2>
            <div class="muted" style="margin-top:3px">Premi i tasti dello scanner senza avviare scansioni per scoprire subito a quale GPIO corrispondono.</div>
          </div>
          <button type="button" id="btnIdentify" class="primary" onclick="toggleIdentifyMode()">Identifica tasti</button>
        </div>
        <div id="idLiveBox" class="id-live" style="display:none"></div>
      </div>

      <div class="cols2">
        <div class="card">
          <div class="card-h"><h2>Sensibilità Pressione Lunga</h2></div>
          <div class="sim-row">
            <div class="sim-head"><span>Soglia pressione lunga</span><strong id="lblLongMs">1.4 s</strong></div>
            <input id="sLongMs" type="range" min="700" max="3000" step="100" value="1400" oninput="document.getElementById('lblLongMs').textContent=(this.value/1000).toFixed(1)+' s'">
          </div>
          <div class="muted" style="margin-top:6px">Tieni premuto finché parte l'azione lunga (con doppio beep se il buzzer è attivo).</div>
        </div>

        <div class="card">
          <div class="card-h">
            <h2>Feedback Buzzer Piezo (opzionale)</h2>
            <button class="sm" onclick="callApi('/api/buzzer/test').then(()=>toast('Segnale test inviato'))">Test Beep</button>
          </div>
          <div class="sw-row" style="padding-top:0">
            <div>
              <div class="sw-t">Abilita buzzer attivo su GPIO</div>
              <div class="sw-d">Collega (+) al pin scelto e (-) a GND (es. GPIO 18 = Pin 12, GND = Pin 14).</div>
            </div>
            <label class="switch"><input id="sBuzOn" type="checkbox"><span class="slider"></span></label>
          </div>
          <div class="sw-row"><div><div class="sw-t">Modalità buzzer passivo (PWM)</div><div class="sw-d">Genera onda quadra per buzzer/speaker da scheda madre PC.</div></div><label class="switch"><input id="sBuzPassive" type="checkbox"><span class="slider"></span></label></div>
          <div class="sim-row"><div class="sim-head"><span>Frequenza PWM</span><span style="display:inline-flex;align-items:center;gap:6px"><input id="sBuzFreqNum" type="number" min="400" max="6000" step="1" value="2048" style="width:82px;text-align:right;font-weight:700" oninput="if(this.value)document.getElementById('sBuzFreq').value=this.value"><strong>Hz</strong></span></div><input id="sBuzFreq" type="range" min="400" max="6000" step="1" value="2048" oninput="document.getElementById('sBuzFreqNum').value=this.value"></div>
          <label class="fld" style="margin-top:8px"><span>Tema sonoro (Melodie)</span><select id="sBuzTheme"><option value="bios">PC BIOS (usa frequenza Hz)</option><option value="macos">macOS (Chime armonico)</option><option value="windows">Windows (Notifica Fluent)</option><option value="linux">Linux / Minimal</option><option value="retro">Retro 8-bit (GameBoy)</option><option value="scifi">Sci-Fi (Droid Chirp)</option><option value="subtle">Discreto (Micro-tick)</option></select></label><div class="mel-row"><button type="button" class="sm" onclick="testBuzPattern('click')">Click</button><button type="button" class="sm" onclick="testBuzPattern('long')">Lungo</button><button type="button" class="sm" onclick="testBuzPattern('ok')">OK</button><button type="button" class="sm" onclick="testBuzPattern('err')">Errore</button><button type="button" class="sm" onclick="testBuzPattern('power')">Power</button></div>
          <label class="fld" style="margin-top:8px"><span>Pin BCM Buzzer</span>
            <select id="sBuzPin">
              <option value="18">GPIO 18 (Pin fisico 12)</option>
              <option value="23">GPIO 23 (Pin fisico 16)</option>
              <option value="24">GPIO 24 (Pin fisico 18)</option>
              <option value="25">GPIO 25 (Pin fisico 22)</option>
              <option value="4">GPIO 4 (Pin fisico 7)</option>
            </select>
          </label>
        </div>
      </div>

      <div id="gpioMatrix" class="cols3"></div>
    </section>

    <!-- VIEW 5: HARDWARE, PATCH & RETE -->
    <section id="v-hw" class="view">
      <div class="page-head">
        <div>
          <h1>Impostazioni Hardware &amp; Paperless</h1>
          <div class="sub">Configura connessione Paperless-ngx, lampada CCFL, driver <code>niash</code> e condivisione <code>saned</code>.</div>
        </div>
        <button class="primary" onclick="saveAllSettings()">Salva e applica</button>
      </div>

      <div class="cols2">
        <div class="col-stack">
          <div class="card">
            <div class="card-h">
              <h2>Connessione Paperless-ngx</h2>
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                <span id="paperlessTestRes" class="tag">Non testato</span>
                <button type="button" class="sm" onclick="testPaperlessLive()">Test connessione</button>
              </div>
            </div>

            <div class="col-stack" style="gap:12px">
              <label class="fld">
                <span>URL Server Paperless</span>
                <input id="sPaperlessUrl" type="text" placeholder="http://192.168.1.100:8000">
              </label>
              <label class="fld">
                <span>API Token</span>
                <div style="display:flex;gap:8px;align-items:center">
                  <input id="sPaperlessToken" type="password" autocomplete="off" placeholder="Incolla il token API di Paperless-ngx" style="flex:1">
                  <button type="button" class="sm" id="btnToggleTok" onclick="toggleTokenVis()">Mostra</button>
                </div>
              </label>
              <div class="form-grid">
                <label class="fld">
                  <span>Prefisso titolo PDF</span>
                  <input id="sPrefix" type="text" placeholder="es. Scan">
                </label>
                <label class="fld">
                  <span>Ritentativo coda (sec)</span>
                  <input id="sQueueRetry" type="number" min="15" max="600" step="5" value="60">
                </label>
              </div>
            </div>

            <div class="sw-row" style="margin-top:8px">
              <div>
                <div class="sw-t">Invio automatico a Paperless</div>
                <div class="sw-d" id="hwPaperlessUrl">Carica automaticamente ogni scansione su Paperless.</div>
              </div>
              <label class="switch"><input id="sAutoUp" type="checkbox"><span class="slider"></span></label>
            </div>
          </div>

          <div class="card">
            <div class="card-h"><h2>Default Scansione</h2></div>
            <div class="form-grid">
              <label class="fld"><span>DPI default</span>
                <select id="sDefDpi"><option value="75">75 DPI</option><option value="150">150 DPI</option><option value="300">300 DPI</option><option value="600">600 DPI</option></select>
              </label>
              <label class="fld"><span>Modalità default</span>
                <select id="sDefMode"><option value="Gray">Scala di grigi</option><option value="Color">Colore</option><option value="Lineart">Bianco/Nero</option></select>
              </label>
            </div>
            <div class="sim-row" style="margin-top:8px">
              <div class="sim-head"><span>Qualità JPEG</span><strong id="lblJpgQ">85%</strong></div>
              <input id="sJpgQ" type="range" min="60" max="95" value="85" oninput="document.getElementById('lblJpgQ').textContent=this.value+'%'">
            </div>
          </div>
        </div>

        <div class="col-stack">
          <div class="card">
            <div class="card-h">
              <h2>Lampada CCFL &amp; Patch Driver niash</h2>
              <button class="sm" onclick="checkPatch()">Ricontrolla driver</button>
            </div>
            <div class="sw-row" style="padding-top:0">
              <div>
                <div class="sw-t">Standby automatico lampada</div>
                <div class="sw-d">Chiude l'handle SANE e spegne la lampada dopo il timeout.</div>
              </div>
              <label class="switch"><input id="sLampAuto" type="checkbox"><span class="slider"></span></label>
            </div>
            <div class="sw-row">
              <div style="flex:1">
                <div class="fld-head"><span class="sw-t">Timeout spegnimento lampada</span><strong style="color:var(--p)" id="lblTimeout">10 min</strong></div>
                <input id="sLampMin" type="range" min="1" max="30" value="10" oninput="document.getElementById('lblTimeout').textContent=this.value+' min'">
              </div>
            </div>
            <div class="sw-row">
              <div>
                <div class="sw-t">Patch niash &middot; Fast Warmup <span id="patchStateBadge" class="tag" style="margin-left:6px">Verifica...</span></div>
                <div class="sw-d">Taglia i 39s di loop a freddo in <code>_WaitForLamp</code>. Attivabile al volo.</div>
              </div>
              <label class="switch"><input id="sFastWarm" type="checkbox"><span class="slider"></span></label>
            </div>
            <div class="sw-row">
              <div style="flex:1">
                <div class="fld-head"><span class="sw-t">Durata Fast Warmup a freddo</span><strong style="color:var(--p)" id="lblWarmSec">8s</strong></div>
                <input id="sWarmSec" type="range" min="0" max="20" value="8" oninput="document.getElementById('lblWarmSec').textContent=this.value+'s'">
              </div>
            </div>
            <div class="sw-row">
              <div>
                <div class="sw-t">Auto-Contrasto software</div>
                <div class="sw-d">Compensa i bianchi quando la lampada CCFL è appena partita.</div>
              </div>
              <label class="switch"><input id="sAutoContrast" type="checkbox"><span class="slider"></span></label>
            </div>
          </div>

          <div class="card">
            <div class="card-h"><h2>Scanner di Rete (saned)</h2></div>
            <div class="sw-row" style="padding-top:0">
              <div>
                <div class="sw-t">Condividi scanner via rete (porta 6566)</div>
                <div class="sw-d">Rilascia la USB da ScanBox e attiva <code>saned.socket</code> per scansionare da PC (es. NAPS2 / SANE). Sincronizzato col pulsante in alto.</div>
              </div>
              <label class="switch"><input id="sSaned" type="checkbox" onchange="toggleSaned(this.checked)"><span class="slider"></span></label>
            </div>
          </div>
        </div>
      </div>
    <!-- WIFI_CARD_START -->
  <div class="card" id="wifiMgrCard">
    <div class="card-h">
      <h2>Rete Wi-Fi &amp; Hotspot di emergenza</h2>
      <button type="button" class="sm" onclick="scanWifiNetworks(true)">Cerca reti</button>
    </div>
    <div class="muted" id="wifiCurInfo" style="margin-bottom:12px">Stato Wi-Fi: verifica in corso...</div>
    <div id="wifiNetList" style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:12px"></div>
    <div class="cols2">
      <label>Nome rete (SSID)<input id="wSsid" type="text" placeholder="Es. WiFi-Ufficio"></label>
      <label>Password Wi-Fi<input id="wPsk" type="password" placeholder="Lascia vuoto se aperta"></label>
    </div>
    <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-top:12px;flex-wrap:wrap">
      <span class="muted" style="font-size:.76rem">Fallback AP: <strong>HP-ScanJet-AP</strong> (pass: <code>scanbox123</code> · <code>192.168.4.1</code>)</span>
      <button type="button" class="primary" onclick="connectWifiNetwork()">Salva e Connetti</button>
    </div>
  </div>
  <!-- WIFI_CARD_END -->
</section>

    <!-- VIEW 6: TELEMETRIA & LOG -->
    <section id="v-logs" class="view">
      <div class="page-head">
        <div>
          <h1>Telemetria &amp; Log Eventi Live</h1>
          <div class="sub">Diagnostica in tempo reale del servizio <code>scanbox</code>.</div>
        </div>
        <button class="sm" onclick="callApi('/api/logs/clear')">Pulisci log</button>
      </div>

      <div class="card">
        <div class="card-h"><h2>Console Eventi</h2></div>
        <div id="logBox" class="log-box"></div>
      </div>
    </section>
  </div>
</div>

<div id="batchModal" class="mac-modal-backdrop" onclick="if(event.target===this)closeBatchModal()">
  <div class="mac-modal" role="dialog" aria-modal="true">
    <div class="mac-modal-head">
      <div>
        <h3>Chiudi e salva fascicolo</h3>
        <div class="muted" id="batchModalSub">Scegli dove salvare il documento multipagina.</div>
      </div>
      <button type="button" class="sm" onclick="closeBatchModal()">&times;</button>
    </div>
    <label class="fld" style="margin-top:14px">
      <span>Titolo documento (opzionale)</span>
      <input id="batchModalTitle" type="text" placeholder="Lascia vuoto per nome automatico...">
    </label>
    <div class="mac-modal-choices">
      <button type="button" class="primary" onclick="confirmFinishBatch(true)">Invia a Paperless-ngx</button>
      <button type="button" onclick="confirmFinishBatch(false)">Scarica PDF</button>
    </div>
    <div class="mac-modal-foot">
      <button type="button" class="sm" onclick="closeBatchModal()">Annulla</button>
    </div>
  </div>
</div>

<!-- LB_START -->
<div id="imgLightbox" class="lb-backdrop" onclick="if(event.target===this)closeImgLightbox()">
  <div class="lb-bar">
    <span id="lbCaption" class="lb-cap">Anteprima</span>
    <div class="lb-acts">
      <button type="button" class="sm" id="lbPrev" onclick="stepImgLightbox(-1)" title="Pagina precedente">&larr;</button>
      <button type="button" class="sm" id="lbNext" onclick="stepImgLightbox(1)" title="Pagina successiva">&rarr;</button>
      <button type="button" class="sm" id="lbZoomBtn" onclick="toggleLbZoom()">Zoom 2x</button>
      <button type="button" class="sm" onclick="closeImgLightbox()" title="Chiudi">&times;</button>
    </div>
  </div>
  <div class="lb-stage" id="lbStage" onclick="if(event.target===this)closeImgLightbox()">
    <img id="lbImg" src="" alt="Anteprima ingrandita" onclick="toggleLbZoom()">
  </div>
</div>
<!-- LB_END -->

<!-- MOB_DOCK_START -->
<div id="mobLiquidDock" class="mob-dock-shell" aria-label="Controlli e navigazione mobile">
  <div id="mobLampPill" class="lg-glass mob-lamp-pill">
    <div class="mob-lamp-left">
      <div class="mob-lamp-ico" id="mobLampIco">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/></svg>
      </div>
      <div class="mob-lamp-txt">
        <div class="mob-lamp-title" id="mobLampTitle">Lampada spenta</div>
        <div class="mob-lamp-sub" id="mobLampSub">Pronto · standby automatico</div>
      </div>
    </div>
    <div class="mob-lamp-acts">
      <button type="button" id="mobLampToggleBtn" class="mob-pill-act" onclick="mobToggleLamp()" aria-label="Preriscalda o spegni lampada" title="Preriscalda / Spegni lampada">
        <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.072-2.143-.224-4.054 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.153.433-2.294 1-3a2.5 2.5 0 0 0 2.5 2.5z"/></svg>
      </button>
      <button type="button" id="mobQuickScanBtn" class="mob-pill-act primary-ico" onclick="doScan('single_upload')" aria-label="Scansiona e invia a Paperless" title="Scansiona → Paperless">
        <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7V5a2 2 0 0 1 2-2h2"/><path d="M17 3h2a2 2 0 0 1 2 2v2"/><path d="M21 17v2a2 2 0 0 1-2 2h-2"/><path d="M7 21H5a2 2 0 0 1-2-2v-2"/><line x1="5" y1="12" x2="19" y2="12"/></svg>
      </button>
    </div>
    <div class="mob-lamp-prog"><span id="mobLampProgFill"></span></div>
  </div>

  <nav id="mobTabBar" class="lg-glass mob-tab-bar" role="tablist">
    <span id="mobTabIndicator" class="mob-tab-ind"></span>
    <button type="button" class="mob-tab active" data-view="dash" onclick="mobGo('dash', this)">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="m3 9 9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><polyline points="9 22 9 12 15 12 15 22"/></svg>
      <span>Home</span>
    </button>
    <button type="button" class="mob-tab" data-view="queue" onclick="mobGo('queue', this)">
      <span class="mob-tab-ico-wrap">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="M17.5 19H9a7 7 0 1 1 6.71-9h1.79a4.5 4.5 0 1 1 0 9Z"/></svg>
        <span class="mob-tab-badge" id="mobQueueBadge" style="display:none">0</span>
      </span>
      <span>Coda</span>
    </button>
    <button type="button" class="mob-tab mob-tab-adv" data-view="gpio" onclick="mobGo('gpio', this)">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/></svg>
      <span>Tasti</span>
    </button>
    <button type="button" class="mob-tab mob-tab-adv" data-view="hw" onclick="mobGo('hw', this)">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/><path d="M15 2v2"/><path d="M15 20v2"/><path d="M2 15h2"/><path d="M2 9h2"/><path d="M20 15h2"/><path d="M20 9h2"/><path d="M9 2v2"/><path d="M9 20v2"/></svg>
      <span>Hardware</span>
    </button>
    <button type="button" class="mob-tab mob-tab-adv" data-view="logs" onclick="mobGo('logs', this)">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>
      <span>Log</span>
    </button>
  </nav>
</div>
<!-- MOB_DOCK_END -->

<div id="toast" class="toast"></div>

<script>
const ACTIONS = {
  single_scan: "Scansione singola",
  add_page: "+ Aggiungi a fascicolo",
  finish_batch: "Chiudi fascicolo",
  clear_batch: "Svuota fascicolo",
  warmup_toggle: "Preriscalda / Spegni lampada",
  saned_toggle: "Toggle Scanner Rete (saned)",
  shutdown_pi: "Spegni Raspberry Pi",
  disabled: "Disabilitato"
};
const SCAN_ACTIONS = new Set(["single_scan", "add_page", "finish_batch"]);
const PIN_INFO = [
  {pin:"27", name:"Tasto 1", phys:"Pin 13 · GPIO 27"},
  {pin:"22", name:"Tasto 2", phys:"Pin 15 · GPIO 22"},
  {pin:"17", name:"Tasto 3", phys:"Pin 11 · GPIO 17"}
];

let hydrated = false;
let pendingDownload = false;
let prevTopPdf = null;
let lastPreviewTs = 0;
let lastState = null;


function fmtMem(mb, opts = {}) {
  const n = Number(mb);
  if (!Number.isFinite(n) || n < 0) return '--';
  const unitSpace = opts.space !== false ? ' ' : '';
  const decimals = opts.decimals ?? 1;
  if (n >= 1024) {
    const gb = n / 1024;
    const label = opts.gbLabel || 'GB';
    const val = (decimals === 0 || Number.isInteger(gb))
      ? String(Math.round(gb))
      : gb.toFixed(decimals).replace(/\.0$/, '');
    return `${val}${unitSpace}${label}`;
  }
  const mbLabel = opts.mbLabel || (unitSpace ? 'MB' : 'M');
  const val = Number.isInteger(n) ? String(n) : n.toFixed(1).replace(/\.0$/, '');
  return `${val}${unitSpace}${mbLabel}`;
}

function esc(s){return String(s??'').replace(/[&<>"']/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));}
function toast(msg){
  const t=document.getElementById('toast');t.textContent=msg;t.classList.add('show');
  clearTimeout(t._tm);t._tm=setTimeout(()=>t.classList.remove('show'),2600);
}
function go(id, el){
  document.querySelectorAll('.nav-btn').forEach(b=>b.classList.remove('active'));
  document.querySelectorAll('.view').forEach(v=>v.classList.remove('active'));
  if(el) el.classList.add('active');
  document.getElementById('v-'+id).classList.add('active');
  document.getElementById('sidebar').classList.remove('open');
}
function toggleCustomArea(){
  document.getElementById('customAreaRow').style.display = document.getElementById('paper').value==='Custom'?'grid':'none';
}

function buildGpioMatrix(){
  const optAct = Object.entries(ACTIONS).map(([k,v])=>`<option value="${k}">${esc(v)}</option>`).join('');
  document.getElementById('gpioMatrix').innerHTML = PIN_INFO.map(p=>`
    <div class="card" style="display:grid;gap:12px;align-content:start">
      <div class="card-h" style="margin-bottom:2px">
        <h2>${p.name}</h2>
        <span class="tag">${p.phys}</span>
      </div>
      ${['short','long'].map(kind=>`
        <div class="trig-box">
          <div class="trig-title">
            <span>${kind==='short'?'CLICK BREVE':'PRESSIONE LUNGA'}</span>
            <button class="sm" onclick="simBtn('${p.pin}','${kind}')">Simula</button>
          </div>
          <label class="fld"><span>Azione</span>
            <select id="g_${p.pin}_${kind}_action" onchange="toggleTrigParams('${p.pin}','${kind}')">${optAct}</select>
          </label>
          <div id="g_${p.pin}_${kind}_params" class="form-grid" style="grid-template-columns:1fr 1fr">
            <label class="fld"><span>DPI</span>
              <select id="g_${p.pin}_${kind}_dpi"><option value="75">75</option><option value="150">150</option><option value="300">300</option><option value="600">600</option></select>
            </label>
            <label class="fld"><span>Modalità</span>
              <select id="g_${p.pin}_${kind}_mode"><option value="Gray">Grigi</option><option value="Color">Colore</option><option value="Lineart">B/N</option></select>
            </label>
            <label class="fld"><span>Area</span>
              <select id="g_${p.pin}_${kind}_paper"><option value="A4">A4</option><option value="A5">A5</option><option value="Receipt">Ricevuta</option><option value="Full">Intero</option></select>
            </label>
            <label class="fld"><span>Destinazione</span>
              <select id="g_${p.pin}_${kind}_upload"><option value="1">Paperless</option><option value="0">Solo locale</option></select>
            </label>
          </div>
        </div>
      `).join('')}
    </div>
  `).join('');
}
buildGpioMatrix();

function toggleTrigParams(pin, kind){
  const act = document.getElementById(`g_${pin}_${kind}_action`).value;
  document.getElementById(`g_${pin}_${kind}_params`).style.display = SCAN_ACTIONS.has(act) ? 'grid' : 'none';
}

async function post(url, body={}){
  const r = await fetch(url, {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  return r.json();
}
async function callApi(url, body={}){ const res = await post(url, body); refresh(); return res; }

function scanParams(){
  return {
    dpi: parseInt(document.getElementById('dpi').value, 10),
    mode: document.getElementById('mode').value,
    paper: document.getElementById('paper').value,
    custom_w: parseInt(document.getElementById('customW').value, 10),
    custom_h: parseInt(document.getElementById('customH').value, 10),
    title: document.getElementById('title').value.trim()
  };
}
async function doScan(action){
  if(action==='single_download') pendingDownload = true;
  const r = await post('/api/scan', {action, ...scanParams()});
  if(r.started) toast('Operazione avviata'); else if(r.error) toast(r.error);
  refresh();
}
async function finishBatch(upload){
  if(!upload) pendingDownload = true;
  await post('/api/batch/finish', {upload, title: document.getElementById('title').value.trim()});
  refresh();
}
async function simBtn(pin, kind){
  await post('/api/gpio/simulate', {pin, kind});
  toast(`Simulato GPIO ${pin} (${kind})`);
  refresh();
}
async function toggleSaned(forceVal){
  const target = (typeof forceVal === 'boolean') ? forceVal : !(lastState && lastState.saned_active);
  const res = await post('/api/saned', {enable: target});
  toast(res.ok ? (target ? 'Scanner di rete ATTIVO (porta 6566)' : 'Modalità saned disattivata') : ('Errore: '+res.error));
  refresh();
}
async function sysPower(action){
  const label = action==='reboot' ? 'riavviare' : 'spegnere in modo sicuro';
  if(!confirm(`Vuoi davvero ${label} questo dispositivo?`)) return;
  await post('/api/system/power', {action});
  toast(action==='reboot' ? 'Riavvio in corso...' : 'Spegnimento sicuro in corso... attendi 10s prima di staccare i 12V');
}
async function checkPatch(){
  const r = await post('/api/check_patch');
  toast(r.installed ? 'Patch niash rilevata!' : 'Driver stock (patch non installata)');
  refresh();
}
async function testPaperless(){
  const r = await post('/api/test_paperless');
  toast(r.ok ? `Paperless OK (${r.ms} ms)` : `Errore Paperless: ${r.error}`);
  refresh();
}
async function saveQuickSliders(){
  await post('/api/settings', {
    jpeg_quality: parseInt(document.getElementById('qJpg').value, 10),
    niash_warmup_sec: parseInt(document.getElementById('qWarm').value, 10),
    lamp_idle_timeout: parseInt(document.getElementById('qLamp').value, 10) * 60
  });
  hydrated = false;
  toast('Parametri rapidi applicati');
  refresh();
}
async function saveAllSettings(){
  const btn_config = {};
  for(const p of PIN_INFO){
    btn_config[p.pin] = {};
    for(const k of ['short','long']){
      btn_config[p.pin][k] = {
        action: document.getElementById(`g_${p.pin}_${k}_action`).value,
        dpi: parseInt(document.getElementById(`g_${p.pin}_${k}_dpi`).value, 10),
        mode: document.getElementById(`g_${p.pin}_${k}_mode`).value,
        paper: document.getElementById(`g_${p.pin}_${k}_paper`).value,
        upload: document.getElementById(`g_${p.pin}_${k}_upload`).value === '1',
        sound: (document.getElementById(`g_${p.pin}_${k}_sound`)||{value:'default'}).value
      };
    }
  }
  await post('/api/settings', {
    lamp_auto_standby: document.getElementById('sLampAuto').checked,
    lamp_idle_timeout: parseInt(document.getElementById('sLampMin').value, 10) * 60,
    niash_fast_warmup: document.getElementById('sFastWarm').checked,
    niash_warmup_sec: parseInt(document.getElementById('sWarmSec').value, 10),
    auto_contrast: document.getElementById('sAutoContrast').checked,
    default_dpi: parseInt(document.getElementById('sDefDpi').value, 10),
    default_mode: document.getElementById('sDefMode').value,
    jpeg_quality: parseInt(document.getElementById('sJpgQ').value, 10),
    title_prefix: document.getElementById('sPrefix').value.trim(),
    paperless_auto_upload: document.getElementById('sAutoUp').checked,
    paperless_url: (document.getElementById('sPaperlessUrl')||{value:''}).value.trim(),
    paperless_token: (document.getElementById('sPaperlessToken')||{value:''}).value.trim(),
    queue_retry_sec: Math.max(15, Math.min(600, parseInt((document.getElementById('sQueueRetry')||{value:'60'}).value, 10) || 60)),
    long_press_ms: parseInt(document.getElementById('sLongMs').value, 10),
    buzzer_enabled: document.getElementById('sBuzOn').checked,
    buzzer_pin: parseInt(document.getElementById('sBuzPin').value, 10),
    buzzer_passive: document.getElementById('sBuzPassive').checked,
    buzzer_freq: Math.max(400, Math.min(6000, parseInt(document.getElementById('sBuzFreqNum').value, 10) || 2048)),
    buzzer_theme: (document.getElementById('sBuzTheme')||{value:'windows'}).value,
    ui_theme: (document.getElementById('sUiTheme')||{value:'liquid-glass'}).value,
    ui_mode: (typeof currentUiMode==='function'?currentUiMode():'simple'),
    ui_accent: (typeof currentUiAccent==='function'?currentUiAccent():'emerald'),
    btn_config
  });
  hydrated = false;
  toast('Tutte le impostazioni salvate');
  refresh();
}

function hydrate(st){
  document.getElementById('dpi').value = String(st.default_dpi);
  document.getElementById('mode').value = st.default_mode;
  document.getElementById('paper').value = st.paper_preset || 'A4';
  toggleCustomArea();

  const mins = Math.max(1, Math.min(30, Math.round((st.lamp_idle_timeout||600)/60)));
  document.getElementById('qJpg').value = st.jpeg_quality||85;
  document.getElementById('qJpgVal').textContent = (st.jpeg_quality||85)+'%';
  document.getElementById('qWarm').value = st.niash_warmup_sec??8;
  document.getElementById('qWarmVal').textContent = (st.niash_warmup_sec??8)+'s';
  document.getElementById('qLamp').value = mins;
  document.getElementById('qLampVal').textContent = mins+' min';

  document.getElementById('sLampAuto').checked = !!st.lamp_auto_standby;
  document.getElementById('sLampMin').value = mins;
  document.getElementById('lblTimeout').textContent = mins+' min';
  document.getElementById('sFastWarm').checked = !!st.niash_fast_warmup;
  document.getElementById('sWarmSec').value = st.niash_warmup_sec??8;
  document.getElementById('lblWarmSec').textContent = (st.niash_warmup_sec??8)+'s';
  document.getElementById('sAutoContrast').checked = !!st.auto_contrast;

  document.getElementById('sDefDpi').value = String(st.default_dpi);
  document.getElementById('sDefMode').value = st.default_mode;
  document.getElementById('sJpgQ').value = st.jpeg_quality||85;
  document.getElementById('lblJpgQ').textContent = (st.jpeg_quality||85)+'%';
  document.getElementById('sPrefix').value = st.title_prefix||'';
  document.getElementById('sAutoUp').checked = !!st.paperless_auto_upload;
  if(document.getElementById('sPaperlessUrl')) document.getElementById('sPaperlessUrl').value = st.paperless_url || '';
  if(document.getElementById('sPaperlessToken')) document.getElementById('sPaperlessToken').value = st.paperless_token || '';
  if(document.getElementById('sQueueRetry')) document.getElementById('sQueueRetry').value = st.queue_retry_sec || 60;

  document.getElementById('sLongMs').value = st.long_press_ms||1400;
  document.getElementById('lblLongMs').textContent = ((st.long_press_ms||1400)/1000).toFixed(1)+' s';
  document.getElementById('sBuzOn').checked = !!st.buzzer_enabled;
  document.getElementById('sBuzPin').value = String(st.buzzer_pin||18);
  document.getElementById('sBuzPassive').checked = st.buzzer_passive !== false;
  document.getElementById('sBuzFreq').value = st.buzzer_freq || 2400;
  document.getElementById('sBuzFreqNum').value = st.buzzer_freq || 2048;
  if(document.getElementById('sBuzTheme')) document.getElementById('sBuzTheme').value = st.buzzer_theme || 'windows';
  if(typeof applyUiTheme==='function') applyUiTheme(st.ui_theme || 'liquid-glass');
  if(typeof applyUiMode==='function') applyUiMode(st.ui_mode || 'simple');
  if(typeof applyUiAccent==='function') applyUiAccent(st.ui_accent || 'emerald', false);

  const bc = st.btn_config || {};
  for(const p of PIN_INFO){
    for(const k of ['short','long']){
      const t = (bc[p.pin] && bc[p.pin][k]) || {};
      document.getElementById(`g_${p.pin}_${k}_action`).value = t.action || 'disabled';
      document.getElementById(`g_${p.pin}_${k}_dpi`).value = String(t.dpi || 150);
      document.getElementById(`g_${p.pin}_${k}_mode`).value = t.mode || 'Gray';
      document.getElementById(`g_${p.pin}_${k}_paper`).value = t.paper || 'A4';
      document.getElementById(`g_${p.pin}_${k}_upload`).value = t.upload===false ? '0' : '1';
      if(typeof ensureBtnSoundControls==='function') ensureBtnSoundControls();
      if(document.getElementById(`g_${p.pin}_${k}_sound`)) document.getElementById(`g_${p.pin}_${k}_sound`).value = t.sound || 'default';
      toggleTrigParams(p.pin, k);
    }
  }
}

function fmtUptime(s){const h=Math.floor(s/3600),m=Math.floor((s%3600)/60);return h>0?`${h}h ${m}m`:`${m}m`;}
function fmtMMSS(s){return `${Math.floor(s/60)}:${String(s%60).padStart(2,'0')}`;}

function renderTrend(scans){
  const box = document.getElementById('trendBox');
  if(!scans || scans.length < 2){
    box.innerHTML = '<div class="muted" style="padding:36px 0;text-align:center">Esegui almeno 2 scansioni per generare il grafico a curve.</div>';
    return;
  }
  const W=660, H=190, pl=34, pr=38, pt=18, pb=26;
  const maxS = Math.max(15, ...scans.map(x=>x.sec));
  const maxK = Math.max(100, ...scans.map(x=>x.kb));
  const stepX = (W - pl - pr) / (scans.length - 1);

  const ptsS = scans.map((d,i)=>[pl+i*stepX, pt+(H-pt-pb)*(1-d.sec/maxS)]);
  const ptsK = scans.map((d,i)=>[pl+i*stepX, pt+(H-pt-pb)*(1-d.kb/maxK)]);
  const path = pts => pts.map((p,i)=>(i?'L':'M')+p[0].toFixed(1)+','+p[1].toFixed(1)).join(' ');
  const areaS = path(ptsS) + ` L${ptsS[ptsS.length-1][0].toFixed(1)},${H-pb} L${ptsS[0][0].toFixed(1)},${H-pb} Z`;

  const grid = [0,0.5,1].map(f=>{
    const y = pt + (H-pt-pb)*(1-f);
    return `<line x1="${pl}" y1="${y}" x2="${W-pr}" y2="${y}" stroke="#232d28" stroke-dasharray="3 3"/>
      <text x="${pl-6}" y="${y+3}" text-anchor="end" fill="#55665d" font-size="10">${Math.round(maxS*f)}s</text>
      <text x="${W-pr+6}" y="${y+3}" text-anchor="start" fill="#55665d" font-size="10">${Math.round(maxK*f)}K</text>`;
  }).join('');

  const labels = scans.map((d,i)=>`<text x="${(pl+i*stepX).toFixed(1)}" y="${H-6}" text-anchor="middle" fill="#82968b" font-size="10">${esc(d.ts)}</text>`).join('');
  const dotsS = ptsS.map((p,i)=>`<circle cx="${p[0].toFixed(1)}" cy="${p[1].toFixed(1)}" r="3.5" fill="${scans[i].warm?'#22c55e':'#f59e0b'}"><title>${scans[i].sec}s (${scans[i].dpi} DPI ${scans[i].mode})</title></circle>`).join('');

  box.innerHTML = `<svg class="line-chart" viewBox="0 0 ${W} ${H}">
    <defs><linearGradient id="gS" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#22c55e" stop-opacity=".28"/><stop offset="100%" stop-color="#22c55e" stop-opacity="0"/></linearGradient></defs>
    ${grid}
    <path d="${areaS}" fill="url(#gS)"/>
    <path d="${path(ptsK)}" fill="none" stroke="#f59e0b" stroke-width="2" stroke-dasharray="4 3" opacity=".85"/>
    <path d="${path(ptsS)}" fill="none" stroke="#22c55e" stroke-width="2.5"/>
    ${dotsS}${labels}
  </svg>`;
}

function renderDonut(mc){
  const g = mc.Gray||0, c = mc.Color||0, l = mc.Lineart||0;
  const tot = g + c + l;
  const R = 42, C = 2*Math.PI*R;
  const segs = [
    {label:'Scala di grigi', val:g, col:'#22c55e'},
    {label:'Colore RGB', val:c, col:'#f59e0b'},
    {label:'Bianco/Nero', val:l, col:'#14b8a6'}
  ];
  let off = 0;
  const rings = tot === 0
    ? `<circle cx="56" cy="56" r="${R}" fill="none" stroke="#232d28" stroke-width="13"/>`
    : segs.map(s=>{
        const len = (s.val/tot)*C;
        const el = `<circle cx="56" cy="56" r="${R}" fill="none" stroke="${s.col}" stroke-width="13" stroke-dasharray="${len.toFixed(1)} ${C.toFixed(1)}" stroke-dashoffset="${(-off).toFixed(1)}" transform="rotate(-90 56 56)"/>`;
        off += len;
        return el;
      }).join('');

  document.getElementById('donutBox').innerHTML = `
    <svg width="112" height="112" viewBox="0 0 112 112">
      ${rings}
      <text x="56" y="54" text-anchor="middle" fill="#edf4ef" font-size="18" font-weight="800">${tot}</text>
      <text x="56" y="68" text-anchor="middle" fill="#82968b" font-size="9">PAGINE</text>
    </svg>
    <div class="legend">
      ${segs.map(s=>{
        const pct = tot ? Math.round(s.val*100/tot) : 0;
        return `<div class="leg-item"><span class="leg-dot" style="background:${s.col}"></span><span>${s.label} <strong>${pct}%</strong></span></div>`;
      }).join('')}
    </div>`;
}

function fmtTriggerShort(t){
  if(!t || t.action==='disabled') return 'Disabilitato';
  const base = ACTIONS[t.action] || t.action;
  if(!SCAN_ACTIONS.has(t.action)) return base;
  return `${base} · ${t.dpi} DPI ${t.mode} ${t.paper}`;
}

async function refresh(){
  try{
    const r = await fetch('/api/status');
    const s = await r.json();
    lastState = s;

    if(!hydrated){ hydrate(s.settings); hydrated = true; }

    // Sidebar & Topbar
    document.getElementById('sideDev').textContent = s.device;
    document.getElementById('sideDot').className = 'dot ' + (s.busy?'busy':(s.saned_active?'cyan':(s.last_error?'err':'ok')));
    document.getElementById('sideSys').textContent = `Disco libero: ${fmtMem(s.telemetry.sd_free_mb, {decimals:1})} · ${s.gpio}`;

    const ts = document.getElementById('topStatusTag');
    ts.className = 'tag ' + (s.busy?'warn':(s.saned_active?'cyan':(s.last_error?'err':'ok')));
    ts.textContent = s.status;

    document.getElementById('topSanedTag').style.display = s.saned_active ? 'inline-flex' : 'none';
    document.getElementById('sSaned').checked = !!s.saned_active;
    const qsb = document.getElementById('quickSanedBtn');
    if(qsb){
      qsb.innerHTML = '<span class="dot ' + (s.saned_active ? 'cyan' : '') + '"></span><span>saned ' + (s.saned_active ? 'ON' : 'OFF') + '</span>';
      qsb.className = 'sm top-saned-btn ' + (s.saned_active ? 'cyan' : '');
    }

    document.getElementById('warmBtn').style.display = (s.lamp_warm || s.saned_active) ? 'none' : 'inline-flex';
    document.getElementById('standbyBtn').style.display = s.lamp_warm ? 'inline-flex' : 'none';

    // Nav badges
    const bb = document.getElementById('navBatchBadge');
    if(bb){ bb.style.display = s.batch.length ? 'inline-block' : 'none'; bb.textContent = s.batch.length; }
    const qb = document.getElementById('navQueueBadge');
    qb.style.display = s.queue.length ? 'inline-block' : 'none';
    qb.textContent = s.queue.length;

    // Errors & Progress
    const eb = document.getElementById('errBanner');
    eb.style.display = s.last_error ? 'block' : 'none';
    eb.textContent = s.last_error || '';

    const pb = document.getElementById('progBanner');
    const bar = document.getElementById('progBar');
    if(s.busy){
      pb.classList.add('active');
      document.getElementById('progPhase').textContent = s.phase;
      document.getElementById('progMeta').textContent = s.progress>0 ? `${s.elapsed.toFixed(1)}s · ${s.progress}%` : `${s.elapsed.toFixed(1)}s`;
      if(s.progress>0){bar.classList.remove('indet');bar.style.width=s.progress+'%';}
      else{bar.classList.add('indet');bar.style.width='35%';}
    } else pb.classList.remove('active');

    // KPI Cards
    const t = s.telemetry;
    document.getElementById('kCpu').textContent = t.cpu_pct + '%';
    document.getElementById('kLoad').textContent = `Load ${t.load1} · Up ${fmtUptime(t.uptime_sec)}`;
    const tt = document.getElementById('tTemp');
    tt.textContent = t.temp_c!==null ? t.temp_c+'°C' : '--';
    tt.className = 'tag ' + (t.temp_c>65?'err':(t.temp_c>55?'warn':'ok'));

    const ramPct = t.ram_total_mb ? Math.round(t.ram_used_mb*100/t.ram_total_mb) : 0;
    document.getElementById('kRam').textContent = `${fmtMem(t.ram_used_mb, {space:false, mbLabel:'M', gbLabel:'G', decimals:1})}/${fmtMem(t.ram_total_mb, {space:false, mbLabel:'M', gbLabel:'G', decimals:1})}`;
    document.getElementById('tRamPct').textContent = ramPct+'%';
    document.getElementById('kShm').textContent = `/dev/shm: ${fmtMem(t.shm_used_mb, {decimals:1})}`;

    document.getElementById('kWifi').textContent = t.wifi_dbm!==null ? t.wifi_dbm+' dBm' : 'N/D';
    document.getElementById('tWifiPct').textContent = t.wifi_pct!==null ? t.wifi_pct+'%' : '--';
    if(typeof updateFooterWifi==='function') updateFooterWifi(t, s.wifi_ssid);
    document.getElementById('kPaperless').textContent = s.paperless_configured ? 'Paperless: Connesso' : 'Paperless: Non conf.';

    const tls = document.getElementById('tLampState');
    tls.className = 'tag ' + (s.lamp_warm ? 'warn' : '');
    tls.textContent = s.lamp_warm ? (s.idle_total>0 ? `Calda ${fmtMMSS(s.idle_left)}` : 'Calda') : 'Spenta';
    if(typeof syncFooterLamp==='function') syncFooterLamp(s);
    document.getElementById('kWarmAvg').textContent = s.stats.avg_warm ? s.stats.avg_warm+'s' : '--s';
    document.getElementById('kColdAvg').textContent = 'A freddo: ' + (s.stats.avg_cold ? s.stats.avg_cold+'s' : '--s');

    document.getElementById('kUploads').textContent = s.stats.total_uploads;
    document.getElementById('kPages').textContent = `Totale: ${s.stats.total_pages} pag. (${s.stats.session_pages} oggi)`;
    const tq = document.getElementById('tQueueStat');
    tq.className = 'tag ' + (s.queue.length ? 'warn' : 'ok');
    tq.textContent = 'Coda ' + s.queue.length;

    // Patch & Paperless labels
    const pInst = s.patch.installed;
    const psb = document.getElementById('patchStateBadge');
    psb.className = 'tag ' + (pInst ? 'ok' : '');
    psb.textContent = pInst ? 'Patch installata' : 'Driver stock';
    document.getElementById('fastBadgeInfo').textContent = (pInst && s.settings.niash_fast_warmup)
      ? `Fast Warmup ATTIVO (${s.settings.niash_warmup_sec}s)` : (pInst ? 'Patch installata (OFF)' : 'Driver stock');
    document.getElementById('hwPaperlessUrl').textContent = s.paperless_url || 'Non configurato in config.env';
    document.getElementById('qUrlInfo').textContent = s.paperless_url || 'Paperless non configurato';

    document.querySelectorAll('.act').forEach(el => el.disabled = s.busy || s.saned_active);

    // Charts & Preview
    renderTrend(s.stats.recent_scans);
    renderDonut(s.stats.mode_counts || {});
    if(s.has_preview && s.preview_ts !== lastPreviewTs){
      lastPreviewTs = s.preview_ts;
      document.getElementById('previewBox').innerHTML = `<img src="/api/preview/last?t=${s.preview_ts}" alt="Anteprima">`;
      const last = s.stats.recent_scans[s.stats.recent_scans.length-1];
      document.getElementById('prevMeta').textContent = last ? `${last.dpi} DPI ${last.mode} · ${last.kb} KB · ${last.sec}s` : 'Pronta';
    }

    // Bottom 3 GPIO summary cards
    const bc = s.settings.btn_config || {};
    const _gcr = document.getElementById('gpioCardsRow');
    if(_gcr) _gcr.innerHTML = PIN_INFO.map(p=>{
      const cfg = bc[p.pin] || {};
      const isLast = s.last_button && String(s.last_button.pin)===p.pin;
      return `<div class="gpio-card">
        <div class="card-h" style="margin:0">
          <strong>${p.name} <span class="muted">(${p.phys})</span></strong>
          ${isLast ? `<span class="tag ok">${esc(s.last_button.ts)}</span>` : '<span class="tag">Pronto</span>'}
        </div>
        <div class="gpio-row">
          <div><div class="muted" style="font-size:.68rem">BREVE</div>${esc(fmtTriggerShort(cfg.short))}</div>
          <button class="sm act" ${s.busy||s.saned_active?'disabled':''} onclick="simBtn('${p.pin}','short')">Test</button>
        </div>
        <div class="gpio-row">
          <div><div class="muted" style="font-size:.68rem">LUNGO</div>${esc(fmtTriggerShort(cfg.long))}</div>
          <button class="sm act" ${s.busy||s.saned_active?'disabled':''} onclick="simBtn('${p.pin}','long')">Test</button>
        </div>
      </div>`;
    }).join('');

    // Batch view
    document.getElementById('batchCount').textContent = s.batch.length;
    const _bfm = document.getElementById('btnFinishModal');
    if(_bfm) _bfm.disabled = s.busy || s.saned_active || s.batch.length===0;
    const _dbb = document.getElementById('dashBatchBox');
    if(_dbb) _dbb.classList.toggle('open', s.batch.length > 0);
    const _dbc = document.getElementById('dashBatchCount');
    if(_dbc) _dbc.textContent = s.batch.length;
    const _bcb = document.getElementById('btnCreateBatch');
    if(_bcb){
      _bcb.disabled = s.busy || s.saned_active || s.batch.length > 0;
      _bcb.textContent = s.batch.length > 0 ? ('Fascicolo (' + s.batch.length + ' pag.)') : 'Crea fascicolo';
    }
    const th = document.getElementById('thumbs');
    if(s.batch.length === 0){
      th.innerHTML = '<span class="muted">Nessuna pagina nel fascicolo.</span>';
    } else {
      th.innerHTML = s.batch.map((p,i)=>`
        <div class="thumb">
          <img src="/api/page/${encodeURIComponent(p.name)}?v=${p.v}" alt="Pag ${i+1}">
          <div class="muted">Pag. ${i+1}</div>
          <div class="thumb-acts">
            <button ${s.busy?'disabled':''} title="Ruota 90°" onclick="callApi('/api/batch/rotate',{name:'${esc(p.name)}'})">↻</button>
            <button ${i===0||s.busy?'disabled':''} onclick="callApi('/api/batch/move',{name:'${esc(p.name)}',dir:-1})">&larr;</button>
            <button ${i===s.batch.length-1||s.busy?'disabled':''} onclick="callApi('/api/batch/move',{name:'${esc(p.name)}',dir:1})">&rarr;</button>
            <button class="danger" ${s.busy?'disabled':''} onclick="callApi('/api/batch/delete',{name:'${esc(p.name)}'})">&times;</button>
          </div>
        </div>`).join('');
    }

    // PDFs in RAM
    const pl = document.getElementById('pdfList');
    const _dpb = document.getElementById('dashPdfBox');
    if(_dpb) _dpb.classList.toggle('open', s.pdfs.length > 0);
    if(s.pdfs.length === 0){
      pl.innerHTML = '<span class="muted">Nessun PDF generato in questa sessione.</span>';
    } else {
      const topName = s.pdfs[0].name;
      if(pendingDownload && !s.busy && topName !== prevTopPdf){
        pendingDownload = false;
        window.location.href = '/api/pdf/' + encodeURIComponent(topName);
      }
      prevTopPdf = topName;
      pl.innerHTML = s.pdfs.map(p=>`
        <div class="list-row">
          <div>
            <strong>${esc(p.name)}</strong>
            <div class="muted">${esc(p.ts)} · ${esc(p.pages)} pag. · ${esc(p.kb)} KB · ${p.uploaded?'Inviato a Paperless':(p.queued?'In coda persistente':'Solo locale')}</div>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            <a class="btn sm" target="_blank" href="/api/pdf/${encodeURIComponent(p.name)}?inline=1">Apri</a>
            <a class="btn sm" href="/api/pdf/${encodeURIComponent(p.name)}">Scarica</a>
            ${p.uploaded?'':`<button class="sm primary" ${s.busy?'disabled':''} onclick="callApi('/api/pdf/retry',{name:'${esc(p.name)}'})">Invia Paperless</button>`}
            <button class="sm danger" ${s.busy?'disabled':''} onclick="callApi('/api/pdf/delete',{name:'${esc(p.name)}'})">&times;</button>
          </div>
        </div>`).join('');
    }

    // Persistent Queue view
    document.getElementById('qCount').textContent = s.queue.length;
    const ql = document.getElementById('queueList');
    if(s.queue.length === 0){
      ql.innerHTML = '<span class="muted">Coda vuota: nessun documento bloccato su SD.</span>';
    } else {
      ql.innerHTML = s.queue.map(q=>`
        <div class="list-row">
          <div>
            <strong>${esc(q.name)}</strong> <span class="tag warn">Tentativi: ${q.attempts}</span>
            <div class="muted">Creato ${esc(q.created_at)} · ${esc(q.kb)} KB · Ultimo errore: ${esc(q.last_error)}</div>
          </div>
          <div style="display:flex;gap:6px">
            <a class="btn sm" href="/api/queue/pdf/${encodeURIComponent(q.name)}">Scarica</a>
            <button class="sm primary" onclick="callApi('/api/queue/retry',{name:'${esc(q.name)}'}).then(()=>toast('Reinvio avviato'))">Riprova</button>
            <button class="sm danger" onclick="callApi('/api/queue/delete',{name:'${esc(q.name)}'})">Elimina</button>
          </div>
        </div>`).join('');
    }

    // Logs
    document.getElementById('logBox').innerHTML = s.logs.map(l=>
      `<div class="log-line ${esc(l.level)}">[${esc(l.ts)}] ${esc(l.msg)}</div>`).join('');

    setTimeout(refresh, s.busy ? 1000 : 2500);
  } catch(e){
    setTimeout(refresh, 3000);
  }
}
refresh();

const UI_THEMES = [
  ['liquid-glass','Liquid Glass'],
  ['cloud-ui','Cloud UI'],
  ['neumorphic','Soft UI'],
  ['paperless-dark','Paperless']
];

function pulseMorph(){
  document.documentElement.classList.add('ui-morphing');
  clearTimeout(window._morphT);
  window._morphT = setTimeout(()=>document.documentElement.classList.remove('ui-morphing'), 380);
}

function applyUiTheme(t){
  const valid = ['liquid-glass','cloud-ui','neumorphic','paperless-dark'];
  t = valid.includes(t) ? t : 'liquid-glass';
  if(typeof pulseMorph==='function') pulseMorph();
  document.documentElement.setAttribute('data-theme', t);
  try{ localStorage.setItem('scanbox_ui_theme', t); }catch(e){}
  const sel = document.getElementById('sUiTheme');
  if(sel && sel.value !== t) sel.value = t;
}

function onUiThemeChange(val){
  applyUiTheme(val);
  fetch('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ui_theme:val})}).catch(()=>{});
}

function testBuzPattern(pat){
  const th = (document.getElementById('sBuzTheme')||{value:'windows'}).value;
  fetch('/api/buzzer/test?pattern='+encodeURIComponent(pat)+'&theme='+encodeURIComponent(th),{method:'POST'})
    .then(()=>{ if(typeof toast==='function') toast('Test '+pat.toUpperCase()+' ('+th+')'); });
}

/* === SUONI PER SINGOLO TASTO === */
const BTN_SOUND_OPTS = [
  ['default','Predefinito (Click / Lungo)'],
  ['none','Muto (nessun suono)'],
  ['click','Click'],
  ['long','Lungo'],
  ['ok','OK (Conferma)'],
  ['err','Errore'],
  ['power','Power']
];
function ensureBtnSoundControls(){
  if(typeof PIN_INFO === 'undefined') return;
  for(const p of PIN_INFO){
    for(const k of ['short','long']){
      const id = 'g_'+p.pin+'_'+k+'_sound';
      if(document.getElementById(id)) continue;
      const actEl = document.getElementById('g_'+p.pin+'_'+k+'_action');
      if(!actEl) continue;
      const anchor = actEl.closest('label') || actEl.parentElement;
      const wrap = document.createElement('label');
      wrap.className = 'fld';
      wrap.innerHTML = '<span>Suono tasto</span><div style="display:flex;gap:6px;align-items:center">'
        + '<select id="'+id+'" style="flex:1">'
        + BTN_SOUND_OPTS.map(([v,l])=>'<option value="'+v+'">'+l+'</option>').join('')
        + '</select>'
        + '<button type="button" class="sm" title="Ascolta suono" onclick="previewBtnSound(\''+p.pin+'\',\''+k+'\')">&#9654;</button>'
        + '</div>';
      anchor.insertAdjacentElement('afterend', wrap);
    }
  }
}
function previewBtnSound(pin, kind){
  const sel = document.getElementById('g_'+pin+'_'+kind+'_sound');
  const val = sel ? sel.value : 'default';
  if(val === 'none'){ if(typeof toast==='function') toast('Suono disattivato per questo tasto'); return; }
  const pat = val === 'default' ? (kind === 'long' ? 'long' : 'click') : val;
  const th = (document.getElementById('sBuzTheme')||{value:'windows'}).value;
  fetch('/api/buzzer/test?pattern='+encodeURIComponent(pat)+'&theme='+encodeURIComponent(th), {method:'POST'})
    .then(()=>{ if(typeof toast==='function') toast('Suono: '+pat.toUpperCase()); });
}

/* === MODALITA IDENTIFICA TASTI === */
let _idActive = false, _idTimer = null, _idLastSeq = 0;
function renderIdentifyUi(){
  const btn = document.getElementById('btnIdentify');
  const box = document.getElementById('idLiveBox');
  const card = document.getElementById('idCard');
  if(!btn || !box) return;
  btn.textContent = _idActive ? 'Ferma identifica' : 'Identifica tasti';
  btn.className = _idActive ? 'sm id-btn-on' : 'primary';
  box.style.display = _idActive ? 'flex' : 'none';
  if(card) card.classList.toggle('id-active-card', _idActive);
}
async function setIdentifyMode(enable){
  try{
    const r = await fetch('/api/gpio/identify', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({enable:!!enable})});
    const d = await r.json();
    _idActive = !!d.active;
    _idLastSeq = d.seq || 0;
    renderIdentifyUi();
    if(_idTimer){ clearInterval(_idTimer); _idTimer = null; }
    if(_idActive){
      const box = document.getElementById('idLiveBox');
      if(box) box.innerHTML = '<span class="dot busy"></span><span>In ascolto... premi un tasto fisico sullo scanner (breve o lungo): nessuna scansione partir&agrave;.</span>';
      _idTimer = setInterval(pollIdentify, 350);
    }
  }catch(e){}
}
function toggleIdentifyMode(){ setIdentifyMode(!_idActive); }
async function pollIdentify(){
  if(!_idActive) return;
  try{
    const r = await fetch('/api/gpio/identify?t=' + Date.now(), {cache:'no-store'});
    const d = await r.json();
    if(!d.active){ _idActive = false; renderIdentifyUi(); clearInterval(_idTimer); _idTimer = null; return; }
    if(d.last && d.last.seq !== _idLastSeq){
      _idLastSeq = d.last.seq;
      const pInfo = (typeof PIN_INFO !== 'undefined') ? PIN_INFO.find(x => String(x.pin) === String(d.last.pin)) : null;
      const pName = pInfo ? (pInfo.name + ' · GPIO ' + d.last.pin) : ('GPIO ' + d.last.pin);
      const kindTxt = d.last.kind === 'long' ? 'Pressione lunga' : 'Click breve';
      const box = document.getElementById('idLiveBox');
      if(box){
        box.innerHTML = '<span class="dot ok"></span><span>Premuto: <strong>' + pName + '</strong> &middot; <strong>' + kindTxt + '</strong> <span class="muted">(' + d.last.ts + ' · #' + d.last.seq + ')</span></span>';
      }
      document.querySelectorAll('.id-hit').forEach(el=>el.classList.remove('id-hit'));
      const actEl = document.getElementById('g_' + d.last.pin + '_' + d.last.kind + '_action');
      if(actEl){
        const trig = actEl.closest('.trig-box');
        const card = actEl.closest('.card');
        [card, trig].forEach(el=>{
          if(!el) return;
          void el.offsetWidth;
          el.classList.add('id-hit');
        });
        if(card) card.scrollIntoView({behavior:'smooth', block:'nearest'});
        clearTimeout(window._idHitT);
        window._idHitT = setTimeout(()=>document.querySelectorAll('.id-hit').forEach(el=>el.classList.remove('id-hit')), 2600);
      }
    }
  }catch(e){}
}

/* === SEMPLICE <-> AVANZATA + RIORDINO LAYOUT & TRANSIZIONI MACOS === */
function currentUiMode(){ return document.documentElement.getAttribute('data-ui-mode') || 'simple'; }

function wrapAdv(el){
  if(!el || el.closest('.adv-collapse')) return;
  const outer = document.createElement('div');
  outer.className = 'adv-collapse';
  const inner = document.createElement('div');
  inner.className = 'adv-collapse-inner';
  el.parentNode.insertBefore(outer, el);
  inner.appendChild(el);
  outer.appendChild(inner);
}

function applyUiMode(mode){
  mode = (mode === 'advanced') ? 'advanced' : 'simple';
  const prev = document.documentElement.getAttribute('data-ui-mode');
  document.documentElement.setAttribute('data-ui-mode', mode);
  try{ localStorage.setItem('scanbox_ui_mode', mode); }catch(e){}
  const bS = document.getElementById('btnModeSimple');
  const bA = document.getElementById('btnModeAdv');
  if(bS) bS.classList.toggle('active', mode === 'simple');
  if(bA) bA.classList.toggle('active', mode === 'advanced');
  if(mode === 'simple'){
    const advView = document.querySelector('#v-gpio.active, #v-hw.active, #v-logs.active');
    if(advView && typeof go === 'function'){
      const firstNav = document.querySelector('.nav-btn');
      if(firstNav) go('dash', firstNav);
    }
  } else if(prev === 'simple'){
    staggerCards('dash');
  }
}

function setUiMode(mode){
  applyUiMode(mode);
  fetch('/api/settings', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({ui_mode:mode})}).catch(()=>{});
}

function staggerCards(viewId){
  const sec = document.getElementById('v-' + viewId);
  if(!sec) return;
  sec.querySelectorAll('.card').forEach((c, idx)=>{
    c.classList.remove('mac-enter');
    c.style.animationDelay = Math.min(idx * 42, 210) + 'ms';
    void c.offsetWidth;
    c.classList.add('mac-enter');
  });
}

(function(){
  let _navSeq = 0;

  function buildCleanStructure(){
    ensureBtnSoundControls();

    const sb = document.querySelector('.sidebar');
    const main = document.querySelector('.main');
    if(sb){
      // 1. Gruppo sinistro: Brand + Stato scanner
      let left = sb.querySelector('.topbar-left');
      if(!left){
        left = document.createElement('div');
        left.className = 'topbar-left';
        sb.insertBefore(left, sb.firstChild);
      }
      ['.brand', '.dev-box'].forEach(sel=>{
        const el = sb.querySelector(sel);
        if(el && el.parentElement !== left) left.appendChild(el);
      });

      // 2. Marca le voci di navigazione avanzate per animarle in topbar
      sb.querySelectorAll('.nav-btn').forEach(btn=>{
        const oc = btn.getAttribute('onclick') || '';
        if(oc.includes("'gpio'") || oc.includes("'hw'") || oc.includes("'logs'")){
          btn.classList.add('nav-adv');
        }
      });

      // 3. Sposta il vecchio side-foot in un footer ordinato a fondo pagina
      const foot = sb.querySelector('.side-foot');
      if(foot && main){
        foot.className = 'sys-footer';
        main.appendChild(foot);
      }

      // 4. Gruppo destro: Segmented Control scorrevole + Selettore Tema
      let right = sb.querySelector('.topbar-right');
      if(!right){
        right = document.createElement('div');
        right.className = 'topbar-right';
        sb.appendChild(right);
      }
      if(!document.getElementById('uiModeBox')){
        const box = document.createElement('div');
        box.id = 'uiModeBox';
        box.className = 'mode-toggle';
        box.innerHTML = '<span class="mode-thumb"></span>'
          + '<button type="button" id="btnModeSimple" onclick="setUiMode(\'simple\')">Semplice</button>'
          + '<button type="button" id="btnModeAdv" onclick="setUiMode(\'advanced\')">Avanzata</button>';
        right.appendChild(box);
      }
      if(!document.getElementById('sUiTheme')){
        const tbox = document.createElement('div');
        tbox.className = 'theme-box';
        tbox.innerHTML = '<select id="sUiTheme" aria-label="Tema" onchange="onUiThemeChange(this.value)">'
          + UI_THEMES.map(([v,l])=>'<option value="'+v+'">'+l+'</option>').join('') + '</select>';
        right.appendChild(tbox);
      }
    }

    // 5. Riordina Dashboard: wrappa le sezioni avanzate per la transizione fluida 0fr <-> 1fr
    const dash = document.getElementById('v-dash');
    if(dash){
      wrapAdv(dash.querySelector('.kpi-grid'));
      const qSaned = document.getElementById('quickSanedBtn');
      if(qSaned) qSaned.classList.add('adv-inline');

      dash.querySelectorAll('.card').forEach(c=>{
        if(c.querySelector('#trendBox') || c.querySelector('#donutBox') || c.querySelector('#qJpg') || c.querySelector('#gpioCardsRow')){
          wrapAdv(c);
        }
      });
    }

    // 6. Applica tema e modalità salvati
    try{
      const savedT = localStorage.getItem('scanbox_ui_theme') || 'liquid-glass';
      const validT = ['liquid-glass','cloud-ui','neumorphic','paperless-dark'];
      document.documentElement.setAttribute('data-theme', validT.includes(savedT) ? savedT : 'liquid-glass');
      const sel = document.getElementById('sUiTheme');
      if(sel) sel.value = document.documentElement.getAttribute('data-theme');
    }catch(e){}
    try{ applyUiMode(localStorage.getItem('scanbox_ui_mode') || 'simple'); }catch(e){}

    // 7. Wrappa go() una sola volta con transizione macOS + chiusura auto Identifica
    if(typeof go === 'function' && !go._cleanWrapped){
      const _baseGo = go;
      go = function(v, el){
        if(_idActive && v !== 'gpio') setIdentifyMode(false);
        const cur = document.querySelector('.view.active');
        const target = document.getElementById('v-' + v);
        if(el && typeof el.scrollIntoView === 'function'){
          el.scrollIntoView({behavior:'smooth', inline:'center', block:'nearest'});
        }
        if(!cur || !target || cur === target){
          const r = _baseGo(v, el);
          staggerCards(v);
          return r;
        }
        const seq = ++_navSeq;
        cur.classList.add('view-leaving');
        setTimeout(()=>{
          if(seq !== _navSeq) return;
          cur.classList.remove('view-leaving');
          _baseGo(v, el);
          staggerCards(v);
          window.scrollTo({top:0, behavior:'smooth'});
        }, 135);
      };
      go._cleanWrapped = true;
    }
  }

  if(document.readyState === 'loading') document.addEventListener('DOMContentLoaded', buildCleanStructure);
  else buildCleanStructure();
})();


/* === TOPBAR SANED + MODALE FASCICOLO + PAPERLESS LIVE === */
function openBatchModal(){
  const m = document.getElementById('batchModal');
  if(!m) return;
  const n = (lastState && lastState.batch) ? lastState.batch.length : 0;
  const sub = document.getElementById('batchModalSub');
  if(sub) sub.textContent = n > 0
    ? (`${n} pagin${n===1?'a':'e'} pront${n===1?'a':'e'} per il PDF. Dove vuoi salvarlo?`)
    : 'Scegli dove salvare il documento multipagina.';
  const tIn = document.getElementById('batchModalTitle');
  const mainT = document.getElementById('title');
  if(tIn && mainT) tIn.value = mainT.value.trim();
  m.classList.add('open');
}
function closeBatchModal(){
  const m = document.getElementById('batchModal');
  if(m) m.classList.remove('open');
}
async function confirmFinishBatch(upload){
  const tIn = document.getElementById('batchModalTitle');
  const mainT = document.getElementById('title');
  const title = tIn ? tIn.value.trim() : (mainT ? mainT.value.trim() : '');
  if(mainT) mainT.value = title;
  closeBatchModal();
  if(!upload) pendingDownload = true;
  await post('/api/batch/finish', {upload: !!upload, title});
  toast(upload ? 'Fascicolo chiuso: invio a Paperless...' : 'Fascicolo chiuso: preparazione download PDF...');
  refresh();
}
function toggleTokenVis(){
  const inp = document.getElementById('sPaperlessToken');
  const btn = document.getElementById('btnToggleTok');
  if(!inp || !btn) return;
  const show = inp.type === 'password';
  inp.type = show ? 'text' : 'password';
  btn.textContent = show ? 'Nascondi' : 'Mostra';
}
async function testPaperlessLive(){
  const url = (document.getElementById('sPaperlessUrl')||{value:''}).value.trim();
  const token = (document.getElementById('sPaperlessToken')||{value:''}).value.trim();
  const badge = document.getElementById('paperlessTestRes');
  if(badge){ badge.className = 'tag warn'; badge.textContent = 'Test in corso...'; }
  const r = await post('/api/test_paperless', {url, token});
  if(badge){
    badge.className = 'tag ' + (r.ok ? 'ok' : 'err');
    badge.textContent = r.ok ? `Connesso (${r.ms} ms)` : `Errore: ${r.error}`;
  }
  toast(r.ok ? `Paperless OK (${r.ms} ms)` : `Errore Paperless: ${r.error}`);
  refresh();
}
document.addEventListener('keydown', e=>{ if(e.key === 'Escape') closeBatchModal(); });

(function(){
  function mountTopbarSaned(){
    const right = document.querySelector('.topbar-right');
    const modeBox = document.getElementById('uiModeBox');
    if(right && !document.getElementById('quickSanedBtn')){
      const b = document.createElement('button');
      b.type = 'button';
      b.id = 'quickSanedBtn';
      b.className = 'sm top-saned-btn';
      b.onclick = ()=>toggleSaned();
      b.innerHTML = '<span class="dot"></span><span>saned OFF</span>';
      if(modeBox && modeBox.parentElement === right) right.insertBefore(b, modeBox);
      else right.insertBefore(b, right.firstChild);
    }
  }
  if(document.readyState === 'loading') document.addEventListener('DOMContentLoaded', ()=>setTimeout(mountTopbarSaned, 0));
  else setTimeout(mountTopbarSaned, 0);
})();


function togglePwrMenu(ev){
  if(ev) ev.stopPropagation();
  const p = document.getElementById('pwrPopover');
  if(p) p.classList.toggle('open');
}
function closePwrMenu(){
  const p = document.getElementById('pwrPopover');
  if(p) p.classList.remove('open');
}
document.addEventListener('click', e=>{
  const w = document.getElementById('pwrMenuWrap');
  if(w && !w.contains(e.target)) closePwrMenu();
});
document.addEventListener('keydown', e=>{ if(e.key === 'Escape') closePwrMenu(); });


/* === JS LIGHTBOX === */
let _lbItems = [], _lbIdx = 0;

function renderImgLightbox(){
  const item = _lbItems[_lbIdx];
  if(!item) return;
  const img = document.getElementById('lbImg');
  const cap = document.getElementById('lbCaption');
  const prev = document.getElementById('lbPrev');
  const next = document.getElementById('lbNext');
  const stage = document.getElementById('lbStage');
  const zbtn = document.getElementById('lbZoomBtn');
  if(img){ img.src = item.src; img.classList.remove('zoomed'); }
  if(stage){ stage.classList.remove('zoomed'); stage.scrollTop = 0; stage.scrollLeft = 0; }
  if(zbtn) zbtn.textContent = 'Zoom 2x';
  if(cap) cap.textContent = item.cap || 'Anteprima';
  const multi = _lbItems.length > 1;
  if(prev){ prev.style.display = multi ? 'inline-flex' : 'none'; prev.disabled = _lbIdx <= 0; }
  if(next){ next.style.display = multi ? 'inline-flex' : 'none'; next.disabled = _lbIdx >= _lbItems.length - 1; }
}

function openImgLightbox(items, idx){
  if(!items || !items.length) return;
  _lbItems = items;
  _lbIdx = Math.max(0, Math.min(idx || 0, items.length - 1));
  renderImgLightbox();
  const lb = document.getElementById('imgLightbox');
  if(lb) lb.classList.add('open');
  document.body.classList.add('lb-open');
}

function closeImgLightbox(){
  const lb = document.getElementById('imgLightbox');
  if(lb) lb.classList.remove('open');
  document.body.classList.remove('lb-open');
}

function stepImgLightbox(delta){
  const n = _lbIdx + delta;
  if(n < 0 || n >= _lbItems.length) return;
  _lbIdx = n;
  renderImgLightbox();
}

function toggleLbZoom(){
  const img = document.getElementById('lbImg');
  const stage = document.getElementById('lbStage');
  const zbtn = document.getElementById('lbZoomBtn');
  if(!img || !stage) return;
  const z = img.classList.toggle('zoomed');
  stage.classList.toggle('zoomed', z);
  if(zbtn) zbtn.textContent = z ? 'Adatta' : 'Zoom 2x';
}

document.addEventListener('click', e=>{
  const img = e.target.closest('#previewBox img, #thumbs img');
  if(!img) return;
  if(img.closest('#thumbs')){
    const all = Array.from(document.querySelectorAll('#thumbs img'));
    const items = all.map((el, i)=>({src: el.src, cap: `Fascicolo · Pagina ${i + 1} di ${all.length}`}));
    openImgLightbox(items, all.indexOf(img));
  } else {
    const meta = (document.getElementById('prevMeta')||{}).textContent || '';
    const cap = (meta && meta !== '--') ? `Ultima anteprima · ${meta}` : 'Ultima anteprima';
    openImgLightbox([{src: img.src, cap}], 0);
  }
});

document.addEventListener('keydown', e=>{
  const lb = document.getElementById('imgLightbox');
  if(!lb || !lb.classList.contains('open')) return;
  if(e.key === 'Escape') closeImgLightbox();
  else if(e.key === 'ArrowLeft') stepImgLightbox(-1);
  else if(e.key === 'ArrowRight') stepImgLightbox(1);
});
/* === END JS LIGHTBOX === */


/* === JS NAV SCROLL HINT === */
(function(){
  let _userTouchedNav = false;

  function updateNavScrollHints(){
    const wrap = document.getElementById('navScrollWrap');
    const nav = wrap && wrap.querySelector('.nav');
    const thumb = document.getElementById('navScrollThumb');
    if(!wrap || !nav) return;
    const sw = nav.scrollWidth, cw = nav.clientWidth, sl = nav.scrollLeft;
    const maxScroll = Math.max(0, sw - cw);
    const scrollable = maxScroll > 6;
    wrap.classList.toggle('is-scrollable', scrollable);
    wrap.classList.toggle('can-left', scrollable && sl > 6);
    wrap.classList.toggle('can-right', scrollable && sl < maxScroll - 6);
    if(thumb && scrollable){
      const pct = Math.max(18, Math.min(92, (cw / sw) * 100));
      const ratio = maxScroll > 0 ? (sl / maxScroll) : 0;
      const travel = (100 - pct) / pct * 100;
      thumb.style.width = pct.toFixed(1) + '%';
      thumb.style.transform = `translateX(${(ratio * travel).toFixed(1)}%)`;
    }
  }

  function nudgeNavPeek(){
    const wrap = document.getElementById('navScrollWrap');
    const nav = wrap && wrap.querySelector('.nav');
    if(!wrap || !nav) return;
    updateNavScrollHints();
    const maxScroll = nav.scrollWidth - nav.clientWidth;
    if(maxScroll <= 8) return;
    wrap.classList.add('nav-hint-pulse');
    clearTimeout(window._navPulseT);
    window._navPulseT = setTimeout(()=>wrap.classList.remove('nav-hint-pulse'), 1800);
    if(nav.scrollLeft < 10){
      _userTouchedNav = false;
      const peek = Math.min(76, maxScroll);
      nav.scrollTo({left: peek, behavior: 'smooth'});
      setTimeout(()=>{
        if(!_userTouchedNav && nav.scrollLeft > 4){
          nav.scrollTo({left: 0, behavior: 'smooth'});
        }
      }, 480);
    }
  }

  function setupNavScrollUi(){
    const sb = document.querySelector('.sidebar');
    const nav = sb && sb.querySelector('.nav');
    if(!sb || !nav || document.getElementById('navScrollWrap')) return;

    const wrap = document.createElement('div');
    wrap.id = 'navScrollWrap';
    wrap.className = 'nav-scroll-wrap';

    const row = document.createElement('div');
    row.className = 'nav-scroll-row';

    const btnL = document.createElement('button');
    btnL.type = 'button';
    btnL.className = 'nav-arrow left';
    btnL.setAttribute('aria-label', 'Scorri a sinistra');
    btnL.innerHTML = '&#8249;';
    btnL.onclick = ()=>{ _userTouchedNav = true; nav.scrollBy({left: -170, behavior: 'smooth'}); };

    const btnR = document.createElement('button');
    btnR.type = 'button';
    btnR.className = 'nav-arrow right';
    btnR.setAttribute('aria-label', 'Scorri a destra');
    btnR.innerHTML = '&#8250;';
    btnR.onclick = ()=>{ _userTouchedNav = true; nav.scrollBy({left: 170, behavior: 'smooth'}); };

    const track = document.createElement('div');
    track.className = 'nav-scroll-track';
    track.innerHTML = '<div id="navScrollThumb" class="nav-scroll-thumb"></div>';

    nav.parentNode.insertBefore(wrap, nav);
    row.appendChild(btnL);
    row.appendChild(nav);
    row.appendChild(btnR);
    wrap.appendChild(row);
    wrap.appendChild(track);

    nav.addEventListener('scroll', updateNavScrollHints, {passive:true});
    nav.addEventListener('touchstart', ()=>{ _userTouchedNav = true; }, {passive:true});
    nav.addEventListener('pointerdown', ()=>{ _userTouchedNav = true; }, {passive:true});
    nav.addEventListener('transitionend', updateNavScrollHints);
    window.addEventListener('resize', updateNavScrollHints);

    if(typeof applyUiMode === 'function' && !applyUiMode._navHintWrapped){
      const _prevApply = applyUiMode;
      applyUiMode = function(mode){
        const was = document.documentElement.getAttribute('data-ui-mode');
        const res = _prevApply(mode);
        setTimeout(updateNavScrollHints, 70);
        setTimeout(updateNavScrollHints, 240);
        setTimeout(()=>{
          updateNavScrollHints();
          if(mode === 'advanced' && was !== 'advanced') nudgeNavPeek();
        }, 420);
        return res;
      };
      applyUiMode._navHintWrapped = true;
    }

    setTimeout(updateNavScrollHints, 120);
    setTimeout(updateNavScrollHints, 500);
  }

  if(document.readyState === 'loading') document.addEventListener('DOMContentLoaded', ()=>setTimeout(setupNavScrollUi, 20));
  else setTimeout(setupNavScrollUi, 20);
})();
/* === END JS NAV SCROLL HINT === */


/* === JS FOOTER LAMP TIMER === */
let _lampSync = null;

function syncFooterLamp(s){
  if(!s) return;
  const st = s.settings || {};
  _lampSync = {
    warm: !!s.lamp_warm,
    busy: !!s.busy,
    status: String(s.status || ''),
    elapsed: Number(s.elapsed || 0),
    saned: !!s.saned_active,
    auto: st.lamp_auto_standby !== false,
    total: Number(s.idle_total || st.lamp_idle_timeout || 600),
    left: Math.max(0, Number(s.idle_left || 0)),
    at: Date.now()
  };
  renderFooterLampTimer();
}

function renderFooterLampTimer(){
  const pill = document.getElementById('footerLampTimer');
  if(!pill || !_lampSync) return;
  const dot = document.getElementById('fltDot');
  const lbl = document.getElementById('fltLabel');
  const tm = document.getElementById('fltTime');
  const fill = document.getElementById('fltFill');
  const x = _lampSync;

  pill.classList.remove('is-warm', 'is-busy', 'is-saned');

  if(x.saned){
    pill.classList.add('is-saned');
    dot.className = 'dot cyan';
    lbl.textContent = 'Scanner in rete (saned)';
    tm.textContent = 'ON';
    fill.style.width = '100%';
    return;
  }
  if(x.busy){
    const stLow = x.status.toLowerCase();
    const liveSec = Math.max(0, Math.floor(x.elapsed + (Date.now() - x.at) / 1000));
    if(stLow.includes('preriscald')){
      pill.classList.add('is-warm');
      dot.className = 'dot busy';
      lbl.textContent = 'Preriscaldamento lampada';
      tm.textContent = liveSec > 0 ? (liveSec + 's') : 'IN CORSO';
      fill.style.width = '100%';
      return;
    }
    if(stLow.includes('invio') || stLow.includes('paperless')){
      pill.classList.add('is-busy');
      dot.className = 'dot ok';
      lbl.textContent = 'Invio a Paperless';
      tm.textContent = 'IN CORSO';
      fill.style.width = '100%';
      return;
    }
    pill.classList.add('is-busy');
    dot.className = 'dot busy';
    lbl.textContent = 'Lampada accesa · Scansione';
    tm.textContent = 'ATTIVA';
    fill.style.width = '100%';
    return;
  }
  if(x.warm){
    pill.classList.add('is-warm');
    if(x.auto && x.total > 0){
      const elapsed = (Date.now() - x.at) / 1000;
      const rem = Math.max(0, Math.ceil(x.left - elapsed));
      const pct = Math.max(0, Math.min(100, (rem / x.total) * 100));
      dot.className = 'dot busy';
      lbl.textContent = 'Spegnimento lampada';
      tm.textContent = fmtMMSS(rem);
      fill.style.width = pct.toFixed(1) + '%';
    } else {
      dot.className = 'dot ok';
      lbl.textContent = 'Lampada calda';
      tm.textContent = 'Sempre ON';
      fill.style.width = '100%';
    }
    return;
  }
  dot.className = 'dot';
  lbl.textContent = 'Lampada spenta';
  tm.textContent = '--:--';
  fill.style.width = '0%';
}

setInterval(renderFooterLampTimer, 500);
/* === END JS FOOTER LAMP TIMER === */


/* === JS MOBILE LIQUID GLASS DOCK === */
const _MOB_ICO_WARM = '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.072-2.143-.224-4.054 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.153.433-2.294 1-3a2.5 2.5 0 0 0 2.5 2.5z"/></svg>';
const _MOB_ICO_OFF = '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M18.36 6.64a9 9 0 1 1-12.73 0"/><line x1="12" y1="2" x2="12" y2="12"/></svg>';

function mobSyncActiveTab(viewId){
  const tabs = document.querySelectorAll('#mobTabBar .mob-tab');
  tabs.forEach(t => t.classList.toggle('active', t.dataset.view === viewId));
  mobPositionIndicator();
}

function mobPositionIndicator(){
  const bar = document.getElementById('mobTabBar');
  const ind = document.getElementById('mobTabIndicator');
  const active = bar && bar.querySelector('.mob-tab.active');
  if(!bar || !ind || !active || !active.offsetWidth){
    if(ind) ind.style.opacity = '0';
    return;
  }
  ind.style.width = active.offsetWidth + 'px';
  ind.style.transform = `translateX(${active.offsetLeft}px)`;
  ind.style.opacity = '1';
}

function mobGo(viewId, btn){
  const deskBtn = document.querySelector(`.nav-btn[onclick*="'${viewId}'"]`);
  if(typeof go === 'function') go(viewId, deskBtn);
  mobSyncActiveTab(viewId);
}

function mobToggleLamp(){
  if(!_lampSync || _lampSync.busy || _lampSync.saned) return;
  if(_lampSync.warm) callApi('/api/standby');
  else callApi('/api/warmup');
}

function renderMobileDock(){
  const pill = document.getElementById('mobLampPill');
  if(!pill) return;

  // Sincronizza badge coda
  const qBadge = document.getElementById('mobQueueBadge');
  if(qBadge && typeof lastState === 'object' && lastState && Array.isArray(lastState.queue)){
    const qn = lastState.queue.length;
    qBadge.style.display = qn > 0 ? 'inline-grid' : 'none';
    qBadge.textContent = qn;
  }

  if(!_lampSync) return;
  const x = _lampSync;
  const title = document.getElementById('mobLampTitle');
  const sub = document.getElementById('mobLampSub');
  const fill = document.getElementById('mobLampProgFill');
  const btnL = document.getElementById('mobLampToggleBtn');
  const btnS = document.getElementById('mobQuickScanBtn');

  pill.classList.remove('is-warm', 'is-busy', 'is-saned');
  if(btnL){
    btnL.disabled = x.busy || x.saned;
    btnL.classList.toggle('is-warm-act', x.warm && !x.busy && !x.saned);
    btnL.innerHTML = x.warm ? _MOB_ICO_OFF : _MOB_ICO_WARM;
    btnL.title = x.warm ? 'Spegni lampada' : 'Preriscalda lampada';
  }
  if(btnS) btnS.disabled = x.busy || x.saned;

  if(x.saned){
    pill.classList.add('is-saned');
    title.textContent = 'Scanner in rete (saned)';
    sub.textContent = 'Porta 6566 attiva · USB condivisa';
    fill.style.width = '100%';
    return;
  }

  if(x.busy){
    const stLow = (x.status || '').toLowerCase();
    const liveSec = Math.max(0, Math.floor(x.elapsed + (Date.now() - x.at) / 1000));
    const phase = (typeof lastState === 'object' && lastState && lastState.phase) ? lastState.phase : 'Operazione in corso...';
    const prog = (typeof lastState === 'object' && lastState && lastState.progress) ? Number(lastState.progress) : 0;
    if(stLow.includes('preriscald')){
      pill.classList.add('is-warm');
      title.textContent = liveSec > 0 ? `Preriscaldamento · ${liveSec}s` : 'Preriscaldamento lampada';
      sub.textContent = phase;
      fill.style.width = '100%';
      return;
    }
    pill.classList.add('is-busy');
    if(stLow.includes('invio') || stLow.includes('paperless')){
      title.textContent = 'Invio a Paperless-ngx';
      sub.textContent = 'Caricamento documento PDF...';
      fill.style.width = '100%';
    } else {
      title.textContent = prog > 0 ? `Scansione · ${prog}%` : `Scansione · ${liveSec}s`;
      sub.textContent = phase;
      fill.style.width = (prog > 0 ? prog : 100) + '%';
    }
    return;
  }

  if(x.warm){
    pill.classList.add('is-warm');
    if(x.auto && x.total > 0){
      const elapsed = (Date.now() - x.at) / 1000;
      const rem = Math.max(0, Math.ceil(x.left - elapsed));
      const pct = Math.max(0, Math.min(100, (rem / x.total) * 100));
      title.textContent = `Lampada calda · ${fmtMMSS(rem)}`;
      sub.textContent = 'Standby automatico · tocca ⏻ per spegnere';
      fill.style.width = pct.toFixed(1) + '%';
    } else {
      title.textContent = 'Lampada calda · Sempre ON';
      sub.textContent = 'Pronta per scansione immediata';
      fill.style.width = '100%';
    }
    return;
  }

  const mins = Math.max(1, Math.round((x.total || 600) / 60));
  title.textContent = 'Lampada spenta';
  sub.textContent = x.auto ? `Pronto · standby ${mins} min` : 'Pronto · standby manuale';
  fill.style.width = '0%';
}

(function(){
  function initMobDock(){
    if(typeof go === 'function' && !go._mobDockWrapped){
      const _prevGo = go;
      go = function(v, el){
        mobSyncActiveTab(v);
        return _prevGo(v, el);
      };
      go._mobDockWrapped = true;
    }
    if(typeof syncFooterLamp === 'function' && !syncFooterLamp._mobDockWrapped){
      const _prevSync = syncFooterLamp;
      syncFooterLamp = function(s){
        const r = _prevSync(s);
        renderMobileDock();
        return r;
      };
      syncFooterLamp._mobDockWrapped = true;
    }
    if(typeof applyUiMode === 'function' && !applyUiMode._mobDockWrapped){
      const _prevMode = applyUiMode;
      applyUiMode = function(mode){
        const r = _prevMode(mode);
        setTimeout(mobPositionIndicator, 50);
        setTimeout(mobPositionIndicator, 220);
        setTimeout(mobPositionIndicator, 430);
        return r;
      };
      applyUiMode._mobDockWrapped = true;
    }
    window.addEventListener('resize', mobPositionIndicator);
    setTimeout(()=>{
      const activeSec = document.querySelector('.view.active');
      const curId = activeSec ? activeSec.id.replace(/^v-/, '') : 'dash';
      mobSyncActiveTab(curId);
      renderMobileDock();
    }, 80);
    setTimeout(mobPositionIndicator, 350);
    setInterval(renderMobileDock, 500);
  }
  if(document.readyState === 'loading') document.addEventListener('DOMContentLoaded', ()=>setTimeout(initMobDock, 40));
  else setTimeout(initMobDock, 40);
})();
/* === END JS MOBILE LIQUID GLASS DOCK === */


/* === JS IOS LIQUID MOTION === */
(function(){
  const VIEW_ORDER = ['dash', 'queue', 'gpio', 'hw', 'logs'];

  function moveDeskPill(animate){
    const nav = document.querySelector('.sidebar .nav');
    const pill = document.getElementById('deskNavPill');
    const active = nav && nav.querySelector('.nav-btn.active');
    if(!nav || !pill || !active || !active.offsetWidth){
      if(pill) pill.style.opacity = '0';
      return;
    }
    const isLiquid = document.documentElement.getAttribute('data-theme') === 'liquid-glass';
    nav.classList.toggle('has-desk-pill', isLiquid);
    if(!isLiquid){ pill.style.opacity = '0'; return; }
    if(animate){
      pill.classList.add('is-gliding');
      clearTimeout(pill._gt);
      pill._gt = setTimeout(()=>pill.classList.remove('is-gliding'), 360);
    }
    pill.style.width = active.offsetWidth + 'px';
    pill.style.transform = `translate3d(${active.offsetLeft}px, 0, 0)`;
    pill.style.opacity = '1';
  }

  function initIosMotion(){
    const nav = document.querySelector('.sidebar .nav');
    if(nav && !document.getElementById('deskNavPill')){
      const pill = document.createElement('span');
      pill.id = 'deskNavPill';
      pill.className = 'desk-nav-pill';
      nav.insertBefore(pill, nav.firstChild);
    }

    // Transizione direzionale stile iOS (sinistra/destra in base all'ordine dei tab)
    if(typeof go === 'function' && !go._iosDirWrapped){
      const _prevGo = go;
      go = function(v, el){
        const cur = document.querySelector('.view.active');
        const curId = cur ? cur.id.replace(/^v-/, '') : 'dash';
        const i0 = VIEW_ORDER.indexOf(curId);
        const i1 = VIEW_ORDER.indexOf(v);
        const shift = (i0 !== -1 && i1 !== -1 && i1 < i0) ? '-24px' : '24px';
        document.documentElement.style.setProperty('--view-shift', shift);
        const res = _prevGo(v, el);
        setTimeout(()=>moveDeskPill(true), 25);
        setTimeout(()=>moveDeskPill(false), 180);
        const mobInd = document.getElementById('mobTabIndicator');
        if(mobInd){
          mobInd.classList.add('is-gliding');
          clearTimeout(mobInd._gt);
          mobInd._gt = setTimeout(()=>mobInd.classList.remove('is-gliding'), 360);
        }
        return res;
      };
      go._iosDirWrapped = true;
    }

    if(typeof applyUiTheme === 'function' && !applyUiTheme._iosPillWrapped){
      const _prevT = applyUiTheme;
      applyUiTheme = function(t){
        const r = _prevT(t);
        setTimeout(()=>moveDeskPill(false), 40);
        return r;
      };
      applyUiTheme._iosPillWrapped = true;
    }

    if(typeof applyUiMode === 'function' && !applyUiMode._iosPillWrapped){
      const _prevM = applyUiMode;
      applyUiMode = function(m){
        const r = _prevM(m);
        setTimeout(()=>moveDeskPill(true), 60);
        setTimeout(()=>moveDeskPill(false), 260);
        setTimeout(()=>moveDeskPill(false), 450);
        return r;
      };
      applyUiMode._iosPillWrapped = true;
    }

    // Riflesso speculare leggero al movimento del puntatore sulle card (solo desktop Liquid Glass)
    if(window.matchMedia && window.matchMedia('(pointer: fine)').matches){
      let rafId = 0, lastEv = null;
      document.addEventListener('pointermove', e=>{
        if(document.documentElement.getAttribute('data-theme') !== 'liquid-glass') return;
        lastEv = e;
        if(rafId) return;
        rafId = requestAnimationFrame(()=>{
          rafId = 0;
          const ev = lastEv;
          const card = ev && ev.target && ev.target.closest ? ev.target.closest('.card, .kpi') : null;
          if(!card) return;
          const r = card.getBoundingClientRect();
          card.style.setProperty('--mx', (ev.clientX - r.left).toFixed(0) + 'px');
          card.style.setProperty('--my', (ev.clientY - r.top).toFixed(0) + 'px');
        });
      }, {passive: true});
    }

    window.addEventListener('resize', ()=>moveDeskPill(false));
    setTimeout(()=>moveDeskPill(false), 90);
    setTimeout(()=>moveDeskPill(false), 420);
  }

  if(document.readyState === 'loading') document.addEventListener('DOMContentLoaded', ()=>setTimeout(initIosMotion, 50));
  else setTimeout(initIosMotion, 50);
})();
/* === END JS IOS LIQUID MOTION === */


/* === JS DYNAMIC ACCENT === */
const UI_ACCENTS = {
  emerald: {name:'Smeraldo', c1:'#22c55e', c2:'#15803d', light:'#86efac'},
  ocean:   {name:'Oceano',   c1:'#38bdf8', c2:'#2563eb', light:'#bae6fd'},
  violet:  {name:'Viola',    c1:'#8a69ff', c2:'#6338f5', light:'#d8b4fe'},
  cyan:    {name:'Ciano',    c1:'#06b6d4', c2:'#0e7490', light:'#a5f3fc'},
  amber:   {name:'Ambra',    c1:'#f59e0b', c2:'#b45309', light:'#fde68a'},
  coral:   {name:'Corallo',  c1:'#fb7185', c2:'#e11d48', light:'#fecdd3'},
  fuchsia: {name:'Fucsia',   c1:'#e879f9', c2:'#a21caf', light:'#f5d0fe'},
  mono:    {name:'Argento',  c1:'#94a3b8', c2:'#475569', light:'#e2e8f0'}
};

function _hexToRgb(hex){
  const h = String(hex || '#22c55e').replace('#','').trim();
  const full = h.length === 3 ? h.split('').map(c=>c+c).join('') : h.padEnd(6,'0').slice(0,6);
  const n = parseInt(full, 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}
function _mixHex(hex, target, ratio){
  const a = _hexToRgb(hex), b = _hexToRgb(target);
  const m = a.map((v,i)=>Math.round(v + (b[i]-v)*ratio));
  return '#' + m.map(v=>v.toString(16).padStart(2,'0')).join('');
}
function _contrastFg(hex){
  const [r,g,b] = _hexToRgb(hex);
  const lum = (0.299*r + 0.587*g + 0.114*b) / 255;
  return lum > 0.68 ? '#08131d' : '#ffffff';
}

let _curAccent = 'emerald';
function currentUiAccent(){ return _curAccent || 'emerald'; }

function applyUiAccent(val, save=false){
  val = String(val || 'emerald').trim();
  let c1, c2, light, label;
  if(UI_ACCENTS[val]){
    ({c1, c2, light} = UI_ACCENTS[val]);
    label = UI_ACCENTS[val].name;
  } else if(/^#[0-9a-fA-F]{6}$/.test(val)){
    c1 = val.toLowerCase();
    c2 = _mixHex(c1, '#000000', 0.34);
    light = _mixHex(c1, '#ffffff', 0.58);
    label = 'Custom';
  } else {
    val = 'emerald';
    ({c1, c2, light} = UI_ACCENTS.emerald);
    label = UI_ACCENTS.emerald.name;
  }
  _curAccent = val;

  if(typeof pulseMorph === 'function') pulseMorph();
  const root = document.documentElement;
  root.setAttribute('data-accent-custom', '1');
  root.style.setProperty('--ac-1', c1);
  root.style.setProperty('--ac-2', c2);
  root.style.setProperty('--ac-light', light);
  root.style.setProperty('--ac-rgb', _hexToRgb(c1).join(','));
  root.style.setProperty('--ac-2-rgb', _hexToRgb(c2).join(','));
  root.style.setProperty('--ac-fg', _contrastFg(c1));

  try{ localStorage.setItem('scanbox_ui_accent', val); }catch(e){}

  const lbl = document.getElementById('accentTriggerLbl');
  if(lbl) lbl.textContent = label;
  const hexLbl = document.getElementById('accentHexLbl');
  if(hexLbl) hexLbl.textContent = c1.toUpperCase();
  const picker = document.getElementById('customAccentInput');
  if(picker && picker.value.toLowerCase() !== c1.toLowerCase()) picker.value = c1;

  document.querySelectorAll('#accentGrid .swatch-btn').forEach(b=>{
    b.classList.toggle('active', b.dataset.accent === val);
  });

  if(save){
    fetch('/api/settings', {
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({ui_accent: val})
    }).catch(()=>{});
  }
}

function onCustomAccentInput(hex){ applyUiAccent(hex, false); }
function onCustomAccentCommit(hex){ applyUiAccent(hex, true); }

function toggleAccentMenu(ev){
  if(ev) ev.stopPropagation();
  if(typeof closePwrMenu === 'function') closePwrMenu();
  const p = document.getElementById('accentPopover');
  if(p) p.classList.toggle('open');
}
function closeAccentMenu(){
  const p = document.getElementById('accentPopover');
  if(p) p.classList.remove('open');
}

(function(){
  function initAccentUi(){
    const grid = document.getElementById('accentGrid');
    if(grid && !grid.children.length){
      grid.innerHTML = Object.entries(UI_ACCENTS).map(([k,v])=>
        `<button type="button" class="swatch-btn" data-accent="${k}" title="${v.name}" style="background:linear-gradient(135deg,${v.c1},${v.c2})" onclick="applyUiAccent('${k}',true)"></button>`
      ).join('');
    }
    if(typeof togglePwrMenu === 'function' && !togglePwrMenu._accWrapped){
      const _origPwr = togglePwrMenu;
      togglePwrMenu = function(ev){ closeAccentMenu(); return _origPwr(ev); };
      togglePwrMenu._accWrapped = true;
    }
    document.addEventListener('click', e=>{
      const w = document.getElementById('accentMenuWrap');
      if(w && !w.contains(e.target)) closeAccentMenu();
    });
    document.addEventListener('keydown', e=>{ if(e.key === 'Escape') closeAccentMenu(); });

    let saved = 'emerald';
    try{ saved = localStorage.getItem('scanbox_ui_accent') || 'emerald'; }catch(e){}
    applyUiAccent(saved, false);
  }
  if(document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initAccentUi);
  else initAccentUi();
})();
/* === END JS DYNAMIC ACCENT === */


/* === JS FOOTER WIFI === */
function updateFooterWifi(t, ssid){
  const el = document.getElementById('footerWifi');
  const nameEl = document.getElementById('footerWifiSsid');
  if(!el || !t) return;
  const pct = (t.wifi_pct !== null && t.wifi_pct !== undefined) ? Number(t.wifi_pct) : null;
  const dbm = (t.wifi_dbm !== null && t.wifi_dbm !== undefined) ? Number(t.wifi_dbm) : null;
  let lvl = 0;
  if(pct !== null && !Number.isNaN(pct) && pct > 0){
    if(pct >= 75) lvl = 3;
    else if(pct >= 45) lvl = 2;
    else lvl = 1;
  } else if(dbm !== null && !Number.isNaN(dbm)){
    if(dbm >= -62) lvl = 3;
    else if(dbm >= -75) lvl = 2;
    else lvl = 1;
  }
  el.classList.remove('lvl-0', 'lvl-1', 'lvl-2', 'lvl-3');
  el.classList.add('lvl-' + lvl);
  const netName = (ssid && String(ssid).trim()) ? String(ssid).trim() : (lvl > 0 ? 'Wi-Fi' : 'LAN');
  if(nameEl) nameEl.textContent = netName;
  el.title = (pct !== null || dbm !== null)
    ? `${netName} · ${pct !== null ? pct + '%' : '--'}${dbm !== null ? ' (' + dbm + ' dBm)' : ''}`
    : `${netName} · segnale non rilevato`;
}
/* === END JS FOOTER WIFI === */


/* === JS WIFI MANAGER === */
async function scanWifiNetworks(doScan=false){
  const info = document.getElementById('wifiCurInfo');
  const list = document.getElementById('wifiNetList');
  if(doScan && info) info.textContent = 'Ricerca reti Wi-Fi in corso...';
  try{
    const r = await fetch('/api/wifi/scan' + (doScan ? '?scan=1' : ''), {cache:'no-store'});
    const d = await r.json();
    if(info){
      if(d.ap_active) info.innerHTML = '<span class="tag warn">Modalità Hotspot attiva</span> &middot; IP: <strong>' + (d.ip||'192.168.4.1') + '</strong>' + (d.note ? ' &middot; ' + d.note : '');
      else info.innerHTML = 'Connesso a: <strong>' + (d.ssid||'--') + '</strong> &middot; IP: <strong>' + (d.ip||'--') + '</strong>';
    }
    if(list && Array.isArray(d.networks)){
      list.innerHTML = d.networks.map(n=>{
        const safe = n.ssid.replace(/'/g, "\\'");
        const dbm = n.dbm !== null ? ` (${n.dbm} dBm)` : '';
        return `<button type="button" class="sm" onclick="document.getElementById('wSsid').value='${safe}'">${n.ssid}${dbm}</button>`;
      }).join('');
    }
  }catch(e){
    if(info) info.textContent = 'Errore lettura stato Wi-Fi';
  }
}

async function connectWifiNetwork(){
  const ssid = (document.getElementById('wSsid')||{}).value || '';
  const psk = (document.getElementById('wPsk')||{}).value || '';
  if(!ssid.trim()){ toast('Inserisci il nome della rete Wi-Fi', true); return; }
  try{
    const r = await fetch('/api/wifi/connect', {
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({ssid: ssid.trim(), psk})
    });
    const d = await r.json();
    if(!d.ok){ toast(d.error || 'Errore salvataggio Wi-Fi', true); return; }
    toast('Wi-Fi salvata! Il Pi si sta collegando alla nuova rete...');
  }catch(e){
    toast('Errore di rete durante il salvataggio', true);
  }
}

(function(){
  if(typeof go === 'function' && !go._wifiMgrWrapped){
    const _prev = go;
    go = function(v, el){
      const res = _prev(v, el);
      if(v === 'hw') scanWifiNetworks(false);
      return res;
    };
    go._wifiMgrWrapped = true;
  }
})();
/* === END JS WIFI MANAGER === */


/* === JS HIDE CLOSE BATCH PARAMS === */
(function(){
  function syncCloseBatchFields(){
    const vg = document.getElementById('v-gpio');
    if(!vg) return;
    vg.querySelectorAll('select').forEach(sel => {
      const opts = Array.from(sel.options || []);
      const isCloseOpt = o => {
        const v = (o && o.value || '').toLowerCase();
        const t = (o && o.textContent || '').toLowerCase();
        return v === 'close_batch' || v === 'finish_batch' || t.includes('chiudi fascicolo') || t.includes('finish batch') || t.includes('close batch');
      };
      const hasClose = opts.some(isCloseOpt);
      if(!hasClose) return;
      const box = sel.closest('.trig-box') || sel.closest('.gpio-card') || sel.parentElement;
      if(!box) return;
      const isClose = isCloseOpt(sel.options[sel.selectedIndex]);

      box.querySelectorAll('label, .lbl, .field-lbl').forEach(lbl => {
        const firstText = (lbl.childNodes[0] && lbl.childNodes[0].nodeType === 3 ? lbl.childNodes[0].textContent : lbl.textContent || '').trim().toLowerCase();
        const target = lbl.querySelector('select') ? lbl : (lbl.parentElement && lbl.parentElement.querySelectorAll('select').length === 1 ? lbl.parentElement : lbl);
        const innerSel = target.querySelector('select');
        const selId = ((innerSel && innerSel.id) || '').toLowerCase();
        const isParam = firstText.startsWith('dpi') || firstText.startsWith('modalit') || firstText.startsWith('mode') || firstText.startsWith('area') || /(?:^|[_-])(dpi|mode|paper|area)(?:$|[_-])/.test(selId);
        if(isParam){
          target.style.display = isClose ? 'none' : '';
        }
      });
    });
  }

  document.addEventListener('change', e => {
    if(e.target && e.target.closest && e.target.closest('#v-gpio')) setTimeout(syncCloseBatchFields, 15);
  });

  function attachObs(){
    const vg = document.getElementById('v-gpio');
    if(vg && !vg._closeObs){
      vg._closeObs = new MutationObserver(() => syncCloseBatchFields());
      vg._closeObs.observe(vg, {childList: true, subtree: true});
    }
    syncCloseBatchFields();
  }

  if(document.readyState === 'loading') document.addEventListener('DOMContentLoaded', attachObs);
  else attachObs();
  setTimeout(attachObs, 400);
  setTimeout(syncCloseBatchFields, 1200);
})();
/* === END JS HIDE CLOSE BATCH PARAMS === */


/* === JS SKEW UI === */
(function(){
  function injectSkewCard(){
    if(document.getElementById('skew-fix-card')) return;
    const hw = document.getElementById('v-hw');
    if(!hw) return;
    const card = document.createElement('div');
    card.id = 'skew-fix-card';
    card.className = 'card';
    card.style.marginTop = '12px';
    card.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px;">
        <div>
          <div style="font-weight:600;">Correzione inclinazione (carrello)</div>
          <div style="font-size:12px;opacity:.75;">Ruota leggermente ogni scansione (+ orario, - antiorario)</div>
        </div>
        <span id="skew-val-lbl" style="font-weight:700;font-variant-numeric:tabular-nums;min-width:68px;text-align:right;">0.0°</span>
      </div>
      <div style="display:flex;align-items:center;gap:10px;">
        <input id="skew-slider" type="range" min="-3.0" max="3.0" step="0.1" value="0" style="flex:1;">
        <button id="skew-reset-btn" type="button" class="btn" style="padding:6px 10px;font-size:12px;">0°</button>
      </div>
    `;
    hw.appendChild(card);

    const sl = document.getElementById('skew-slider');
    const lb = document.getElementById('skew-val-lbl');
    const rb = document.getElementById('skew-reset-btn');
    const fmt = v => (Number(v) > 0 ? '+' : '') + Number(v).toFixed(1) + '°';
    let tmr = null;

    async function saveSkew(val){
      lb.textContent = fmt(val) + ' …';
      try {
        const r = await fetch('/api/skew?deg=' + encodeURIComponent(Number(val).toFixed(1)), { method: 'POST' });
        const d = await r.json();
        if(d && d.ok) lb.textContent = fmt(d.skew_deg) + ' ✓';
        else lb.textContent = fmt(val) + ' !';
      } catch(e){
        lb.textContent = fmt(val) + ' !';
      }
    }

    sl.addEventListener('input', () => {
      lb.textContent = fmt(sl.value);
      clearTimeout(tmr);
      tmr = setTimeout(() => saveSkew(sl.value), 350);
    });
    sl.addEventListener('change', () => {
      clearTimeout(tmr);
      saveSkew(sl.value);
    });
    rb.addEventListener('click', () => {
      clearTimeout(tmr);
      sl.value = '0';
      saveSkew(0);
    });

    fetch('/api/status').then(r => r.json()).then(d => {
      if(typeof d.skew_deg === 'number'){
        sl.value = d.skew_deg.toFixed(1);
        lb.textContent = fmt(d.skew_deg);
      }
    }).catch(()=>{});
  }
  if(document.readyState === 'loading') document.addEventListener('DOMContentLoaded', injectSkewCard);
  else injectSkewCard();
  setTimeout(injectSkewCard, 500);
})();
/* === END JS SKEW UI === */


/* === JS CLEAR STATS UI === */
(function(){
  function injectClearStatsBtn(){
    if(document.getElementById('clear-stats-bar')) return;
    const target = document.getElementById('trendBox') || document.getElementById('v-hw');
    if(!target) return;
    const bar = document.createElement('div');
    bar.id = 'clear-stats-bar';
    bar.style.cssText = 'display:flex;justify-content:flex-end;margin-top:10px;';
    bar.innerHTML = `<button id="clear-stats-btn" type="button" class="btn" style="padding:6px 12px;font-size:12px;border-color:rgba(239,68,68,.45);color:#fca5a5;">Azzera dati e grafici</button>`;
    if(target.id === 'trendBox') target.insertAdjacentElement('afterend', bar);
    else target.appendChild(bar);

    const btn = document.getElementById('clear-stats-btn');
    btn.addEventListener('click', async () => {
      if(!confirm('Azzerare tutti i contatori, i grafici e la cronologia scansioni?\n(Le impostazioni e i tasti non verranno toccati.)')) return;
      btn.disabled = true;
      btn.textContent = 'Azzeramento…';
      try {
        const r = await fetch('/api/stats/clear', { method: 'POST' });
        const d = await r.json();
        if(d && d.ok){
          location.reload();
        } else {
          alert('Errore azzeramento: ' + (d && d.error ? d.error : 'risposta non valida'));
          btn.disabled = false;
          btn.textContent = 'Azzera dati e grafici';
        }
      } catch(e){
        alert('Errore di rete durante l\'azzeramento');
        btn.disabled = false;
        btn.textContent = 'Azzera dati e grafici';
      }
    });
  }
  if(document.readyState === 'loading') document.addEventListener('DOMContentLoaded', injectClearStatsBtn);
  else injectClearStatsBtn();
  setTimeout(injectClearStatsBtn, 500);
})();
/* === END JS CLEAR STATS UI === */


/* === JS UPDATER UI === */
(function(){
  function injectUpdaterCard(){
    if(document.getElementById('updater-card')) return;
    const hw = document.getElementById('v-hw');
    if(!hw) return;
    const card = document.createElement('div');
    card.id = 'updater-card';
    card.className = 'card';
    card.style.marginTop = '12px';
    card.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px;">
        <div>
          <h2 style="margin:0;font-size:15px;">Aggiornamenti &amp; Fork GitHub</h2>
          <div class="muted" style="font-size:12px;">Aggiorna da GitHub Releases o da un fork (preserva config.env, impostazioni, statistiche e coda).</div>
        </div>
        <span class="tag" id="updCurVer">Versione: --</span>
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px;">
        <input id="updRepoInput" type="text" placeholder="Spark5320/scanbox" style="flex:1;min-width:210px;" value="Spark5320/scanbox">
        <button type="button" class="sm" id="btnUpdCheck" onclick="checkScanboxUpdate()">Controlla aggiornamenti</button>
        <button type="button" class="sm primary" id="btnUpdApply" onclick="applyScanboxUpdate()">Aggiorna ora</button>
      </div>
      <div class="muted" id="updStatusMsg" style="font-size:12px;">Inserisci un repository GitHub (owner/repo) e clicca Controlla aggiornamenti.</div>
    `;
    hw.appendChild(card);

    fetch('/api/status', {cache:'no-store'}).then(r=>r.json()).then(s=>{
      const repo = (s && s.settings && s.settings.update_repo) || 'Spark5320/scanbox';
      const inp = document.getElementById('updRepoInput');
      if(inp) inp.value = repo;
    }).catch(()=>{});
  }

  window.checkScanboxUpdate = async function(){
    const inp = document.getElementById('updRepoInput');
    const msg = document.getElementById('updStatusMsg');
    const badge = document.getElementById('updCurVer');
    const repo = (inp && inp.value || '').trim() || 'Spark5320/scanbox';
    if(msg) msg.textContent = 'Controllo su GitHub in corso...';
    try{
      const r = await fetch('/api/update/check?repo=' + encodeURIComponent(repo), {cache:'no-store'});
      const d = await r.json();
      if(!d.ok){
        if(msg) msg.textContent = 'Errore controllo aggiornamenti: ' + (d.error || '');
        return;
      }
      if(badge) badge.textContent = 'Versione: ' + d.local_version;
      if(d.has_update){
        if(msg) msg.textContent = `Disponibile ${d.remote_version} (${d.source}) su ${d.repo}`;
      }else{
        if(msg) msg.textContent = `Già aggiornato (${d.remote_version}) su ${d.repo}`;
      }
    }catch(e){
      if(msg) msg.textContent = 'Errore di rete durante il controllo';
    }
  };

  window.applyScanboxUpdate = async function(){
    const inp = document.getElementById('updRepoInput');
    const msg = document.getElementById('updStatusMsg');
    const btn = document.getElementById('btnUpdApply');
    const repo = (inp && inp.value || '').trim() || 'Spark5320/scanbox';
    if(!confirm(`Aggiornare ScanBox da ${repo}?\n(config.env, impostazioni e coda resteranno intatti.)`)) return;
    if(btn) btn.disabled = true;
    if(msg) msg.textContent = 'Download e verifica aggiornamento in corso...';
    try{
      const r = await fetch('/api/update/apply', {
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body:JSON.stringify({repo})
      });
      const d = await r.json();
      if(!d.ok){
        if(msg) msg.textContent = 'Errore aggiornamento: ' + (d.error || '');
        if(btn) btn.disabled = false;
        return;
      }
      if(msg) msg.textContent = `Aggiornato a ${d.version}! Riavvio servizio in corso...`;
      if(typeof toast === 'function') toast('Aggiornamento completato: riavvio servizio...');
      setTimeout(()=>location.reload(), 5000);
    }catch(e){
      if(msg) msg.textContent = 'Errore di rete durante l\'aggiornamento';
      if(btn) btn.disabled = false;
    }
  };

  if(document.readyState === 'loading') document.addEventListener('DOMContentLoaded', injectUpdaterCard);
  else injectUpdaterCard();
  setTimeout(injectUpdaterCard, 500);
})();
/* === END JS UPDATER UI === */

/* === JS I18N ENGINE === */
(function(){
  const SKIP_TAGS = new Set(['SCRIPT','STYLE','NOSCRIPT','CODE','PRE','TEXTAREA']);
  const ATTRS = ['placeholder','title','aria-label'];
  const nodeRec = new WeakMap();
  const attrRec = new WeakMap();

  let i18nData = null;
  let activeLang = 'it';
  let exactMap = {};
  let regexList = [];
  let applying = false;

  function resolveLang(selected, available) {
    const codes = new Set((available || []).map(x => x.code));
    if (selected && selected !== 'auto' && codes.has(selected)) return selected;
    const nav = ((navigator.languages && navigator.languages[0]) || navigator.language || 'en').toLowerCase();
    const short = nav.split('-')[0];
    if (codes.has(short)) return short;
    return codes.has('en') ? 'en' : 'it';
  }

  function translateCore(str) {
    if (!str || activeLang === 'it') return str;
    // Gestisce prefisso timestamp dei log live: [HH:MM:SS] Messaggio
    const logM = str.match(/^(\[\d{2}:\d{2}:\d{2}\]\s+)(.+)$/);
    if (logM) {
      return logM[1] + translateCore(logM[2]);
    }
    const norm = str.replace(/\s+/g, ' ').trim();
    if (!norm) return str;
    if (Object.prototype.hasOwnProperty.call(exactMap, norm)) {
      return exactMap[norm];
    }
    for (let i = 0; i < regexList.length; i++) {
      const [rx, rep] = regexList[i];
      if (rx.test(norm)) {
        return norm.replace(rx, rep);
      }
    }
    return str;
  }

  function translatePreservingSpace(raw) {
    if (!raw || typeof raw !== 'string') return raw;
    const m = raw.match(/^(\s*)([\s\S]*?)(\s*)$/);
    if (!m || !m[2]) return raw;
    const out = translateCore(m[2]);
    return out === m[2] ? raw : (m[1] + out + m[3]);
  }

  function isSkipped(node) {
    let el = node.nodeType === 1 ? node : node.parentElement;
    while (el) {
      if (SKIP_TAGS.has(el.tagName) || el.getAttribute('data-no-i18n') === '1') return true;
      el = el.parentElement;
    }
    return false;
  }

  function processTextNode(node, force) {
    if (!node || node.nodeType !== 3 || isSkipped(node)) return;
    const cur = node.nodeValue;
    if (!cur || !cur.trim()) return;
    let rec = nodeRec.get(node);
    if (!rec) {
      rec = { src: cur, out: cur };
      nodeRec.set(node, rec);
    } else if (cur !== rec.out) {
      rec.src = cur;
    } else if (!force) {
      return;
    }
    const next = activeLang === 'it' ? rec.src : translatePreservingSpace(rec.src);
    rec.out = next;
    if (node.nodeValue !== next) node.nodeValue = next;
  }

  function processElementAttrs(el, force) {
    if (!el || el.nodeType !== 1 || isSkipped(el)) return;
    let map = attrRec.get(el);
    for (const a of ATTRS) {
      if (!el.hasAttribute(a)) continue;
      const cur = el.getAttribute(a);
      if (!cur || !cur.trim()) continue;
      if (!map) { map = {}; attrRec.set(el, map); }
      let rec = map[a];
      if (!rec) {
        rec = { src: cur, out: cur };
        map[a] = rec;
      } else if (cur !== rec.out) {
        rec.src = cur;
      } else if (!force) {
        continue;
      }
      const next = activeLang === 'it' ? rec.src : translatePreservingSpace(rec.src);
      rec.out = next;
      if (el.getAttribute(a) !== next) el.setAttribute(a, next);
    }
  }

  function walkAndTranslate(root, force) {
    if (!root) return;
    applying = true;
    try {
      if (root.nodeType === 3) {
        processTextNode(root, force);
      } else if (root.nodeType === 1) {
        processElementAttrs(root, force);
        const tw = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
        let n = tw.nextNode();
        while (n) {
          if (n.nodeType === 3) processTextNode(n, force);
          else if (n.nodeType === 1) processElementAttrs(n, force);
          n = tw.nextNode();
        }
      }
    } finally {
      applying = false;
    }
  }

  function applyBundle(langCode) {
    activeLang = langCode;
    document.documentElement.lang = langCode;
    const b = (i18nData && i18nData.bundles && i18nData.bundles[langCode]) || { exact: {}, patterns: [] };
    exactMap = b.exact || {};
    regexList = [];
    for (const pair of (b.patterns || [])) {
      try { regexList.push([new RegExp(pair[0]), pair[1]]); } catch (e) {}
    }
    walkAndTranslate(document.body, true);
  }

  function populateSelect() {
    const sel = document.getElementById('sUiLang');
    if (!sel || !i18nData) return;
    sel.innerHTML = '';
    const autoOpt = document.createElement('option');
    autoOpt.value = 'auto';
    autoOpt.textContent = '🌐 Auto';
    sel.appendChild(autoOpt);
    for (const item of (i18nData.available || [])) {
      const o = document.createElement('option');
      o.value = item.code;
      o.textContent = item.code.toUpperCase() + ' · ' + item.name;
      sel.appendChild(o);
    }
    sel.value = i18nData.selected || 'auto';
  }

  window.onUiLangChange = async function(val) {
    try {
      const r = await fetch('/api/lang', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({lang: val})
      });
      const d = await r.json();
      if (d && d.ok && i18nData) {
        i18nData.selected = d.selected;
        applyBundle(resolveLang(d.selected, i18nData.available));
      }
    } catch (e) {}
  };

  // Wrapper per toast / confirm / alert
  if (typeof window.toast === 'function' && !window.toast.__i18n) {
    const _origToast = window.toast;
    window.toast = function(msg, ...rest) {
      return _origToast.call(this, translateCore(String(msg ?? '')), ...rest);
    };
    window.toast.__i18n = true;
  }
  const _origConfirm = window.confirm.bind(window);
  window.confirm = function(msg) { return _origConfirm(translateCore(String(msg ?? ''))); };
  const _origAlert = window.alert.bind(window);
  window.alert = function(msg) { return _origAlert(translateCore(String(msg ?? ''))); };

  const obs = new MutationObserver((muts) => {
    if (applying || !i18nData) return;
    applying = true;
    try {
      for (const m of muts) {
        if (m.type === 'characterData') {
          processTextNode(m.target, false);
        } else if (m.type === 'attributes') {
          processElementAttrs(m.target, false);
        } else if (m.type === 'childList') {
          for (const n of m.addedNodes) walkAndTranslate(n, false);
        }
      }
    } finally {
      applying = false;
    }
  });

  async function initI18n() {
    try {
      const r = await fetch('/api/i18n', {cache: 'no-store'});
      i18nData = await r.json();
      populateSelect();
      applyBundle(resolveLang(i18nData.selected, i18nData.available));
      obs.observe(document.body, {
        childList: true,
        subtree: true,
        characterData: true,
        attributes: true,
        attributeFilter: ATTRS
      });
    } catch (e) {}
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initI18n);
  else initI18n();
})();
/* === END JS I18N ENGINE === */

</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _send_json(self, obj, code=200):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path.split("?")[0] == "/api/gpio/identify":
            self._send_json(IDENTIFY_STATE)
            return
        if path == "/":
            data = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/status":
            self._send_json(STATE.snapshot())
            return
        # === I18N GET API ===
        if path == "/api/i18n":
            self._send_json(load_locales_bundle())
            return
        # === END I18N GET API ===
        # === WIFI SCAN GET API ===
        if path == "/api/wifi/scan":
            do_scan = (qs.get("scan") == ["1"])
            return self._send_json(_wifi_status_and_scan(do_scan=do_scan))
        # === END WIFI SCAN GET API ===
        # === UPDATER GET API ===
        if path == "/api/update/check":
            repo_q = (qs.get("repo") or [""])[0].strip()
            self._send_json(check_github_update(repo_q or None))
            return
        # === END UPDATER GET API ===

        if path == "/api/preview/last" and LAST_PREVIEW.exists():
            data = LAST_PREVIEW.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path.startswith("/api/page/"):
            name = os.path.basename(path[len("/api/page/"):])
            fp = BATCH_DIR / name
            if fp.exists():
                data = fp.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

        if path.startswith("/api/pdf/"):
            name = os.path.basename(path[len("/api/pdf/"):])
            fp = PDF_DIR / name
            if fp.exists():
                data = fp.read_bytes()
                disp = "inline" if qs.get("inline") == ["1"] else "attachment"
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", f'{disp}; filename="{name}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

        if path.startswith("/api/queue/pdf/"):
            name = os.path.basename(path[len("/api/queue/pdf/"):])
            fp = QUEUE_DIR / name
            if fp.exists():
                data = fp.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

        self.send_error(404)

    def do_POST(self):
        path = urlparse(self.path).path
        body = self._read_json()


        # === SKEW API ===
        if path == "/api/skew":
            import urllib.parse as _up
            _qs = _up.parse_qs(_up.urlparse(self.path).query)
            try:
                deg = round(max(-5.0, min(5.0, float(_qs.get("deg", ["0"])[0]))), 1)
                SETTINGS["skew_deg"] = deg
                if "save_settings" in globals():
                    save_settings()
                else:
                    Path("/opt/scanbox/settings.json").write_text(json.dumps(SETTINGS, indent=2), encoding="utf-8")
                _out = json.dumps({"ok": True, "skew_deg": deg}).encode("utf-8")
                self.send_response(200)
            except Exception as e:
                _out = json.dumps({"ok": False, "error": str(e)}).encode("utf-8")
                self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(_out)))
            self.end_headers()
            self.wfile.write(_out)
            return
        # === END SKEW API ===
        # === CLEAR STATS API ===
        if path == "/api/stats/clear":
            try:
                _lock = getattr(STATE, "lock", None)
                if _lock is not None:
                    with _lock:
                        if STATS_FILE.exists():
                            STATS_FILE.unlink()
                        STATE.stats = load_stats()
                        save_json_atomic(STATS_FILE, STATE.stats)
                else:
                    if STATS_FILE.exists():
                        STATS_FILE.unlink()
                    STATE.stats = load_stats()
                    save_json_atomic(STATS_FILE, STATE.stats)
                STATE.log("Statistiche, contatori e dati grafici azzerati", "ok")
                _out = json.dumps({"ok": True}).encode("utf-8")
                self.send_response(200)
            except Exception as e:
                _out = json.dumps({"ok": False, "error": str(e)}).encode("utf-8")
                self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(_out)))
            self.end_headers()
            self.wfile.write(_out)
            return
        # === END CLEAR STATS API ===
        # === I18N POST API ===
        if path == "/api/lang":
            try:
                _qs = parse_qs(urlparse(self.path).query)
                _body = body if isinstance(body, dict) else {}
                code = str((_qs.get("code") or [_body.get("lang") or "auto"])[0]).strip().lower()
                bundle = load_locales_bundle()
                valid = {"auto"} | {x["code"] for x in bundle["available"]}
                if code not in valid:
                    code = "auto"
                _lock = getattr(STATE, "lock", None)
                def _persist_lang():
                    SETTINGS["ui_lang"] = code
                    if "save_settings" in globals():
                        save_settings()
                    elif "save_json_atomic" in globals() and "SETTINGS_FILE" in globals():
                        save_json_atomic(SETTINGS_FILE, SETTINGS)
                    else:
                        (BASE_DIR / "settings.json").write_text(json.dumps(SETTINGS, indent=2), encoding="utf-8")
                if _lock is not None:
                    with _lock:
                        _persist_lang()
                else:
                    _persist_lang()
                self._send_json({"ok": True, "selected": code})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 400)
            return
        # === END I18N POST API ===
        # === UPDATER POST API ===
        if path == "/api/update/repo":
            _b = body if isinstance(body, dict) else {}
            repo = str(_b.get("repo") or "").strip()
            if not REPO_RE.match(repo):
                self._send_json({"ok": False, "error": "Formato repository non valido (usa owner/repo)"}, 400)
                return
            SETTINGS["update_repo"] = repo
            if "save_settings" in globals():
                save_settings()
            elif "save_json_atomic" in globals() and "SETTINGS_FILE" in globals():
                save_json_atomic(SETTINGS_FILE, SETTINGS)
            self._send_json({"ok": True, "repo": repo})
            return

        if path == "/api/update/apply":
            _b = body if isinstance(body, dict) else {}
            repo = str(_b.get("repo") or "").strip() or None
            res = apply_github_update(repo)
            self._send_json(res, 200 if res.get("ok") else 400)
            return
        # === END UPDATER POST API ===

        if path == "/api/warmup":
            ok = start_job(job_warmup)
            self._send_json({"started": ok}, 202 if ok else 409)
            return

        if path == "/api/standby":
            ok = start_job(job_standby)
            self._send_json({"started": ok}, 202 if ok else 409)
            return

        if path == "/api/scan":
            if STATE.saned_active:
                self._send_json({"started": False, "error": "Disattiva prima Modalità saned"}, 409)
                return
            action = body.get("action", "single_upload")
            dpi = int(body.get("dpi", SETTINGS["default_dpi"]))
            mode = body.get("mode", SETTINGS["default_mode"])
            area = resolve_area(body.get("paper"), body.get("custom_w"), body.get("custom_h"))
            title = body.get("title", "")
            if action == "add_page":
                ok = start_job(job_add_page, dpi=dpi, mode=mode, area=area, source="Web")
            elif action == "single_download":
                ok = start_job(job_single, dpi=dpi, mode=mode, area=area, title=title, upload=False, source="Web")
            else:
                ok = start_job(job_single, dpi=dpi, mode=mode, area=area, title=title, upload=True, source="Web")
            self._send_json({"started": ok}, 202 if ok else 409)
            return

        if path == "/api/batch/finish":
            ok = start_job(job_finish_batch, title=body.get("title", ""), upload=bool(body.get("upload", True)), source="Web")
            self._send_json({"started": ok}, 202 if ok else 409)
            return

        if path == "/api/batch/clear":
            if not STATE.busy:
                for n in STATE.batch_pages:
                    (BATCH_DIR / n).unlink(missing_ok=True)
                STATE.batch_pages.clear()
                STATE.page_versions.clear()
                STATE.log("Fascicolo svuotato")
            self._send_json({"ok": True})
            return

        if path == "/api/batch/delete":
            name = os.path.basename(body.get("name", ""))
            if not STATE.busy and name in STATE.batch_pages:
                (BATCH_DIR / name).unlink(missing_ok=True)
                STATE.batch_pages.remove(name)
                STATE.page_versions.pop(name, None)
                STATE.log(f"Rimossa pagina {name}")
            self._send_json({"ok": True})
            return

        if path == "/api/batch/move":
            name = os.path.basename(body.get("name", ""))
            delta = int(body.get("dir", 0))
            if not STATE.busy and name in STATE.batch_pages:
                idx = STATE.batch_pages.index(name)
                new_idx = idx + delta
                if 0 <= new_idx < len(STATE.batch_pages):
                    STATE.batch_pages[idx], STATE.batch_pages[new_idx] = STATE.batch_pages[new_idx], STATE.batch_pages[idx]
            self._send_json({"ok": True})
            return

        if path == "/api/batch/rotate":
            name = os.path.basename(body.get("name", ""))
            fp = BATCH_DIR / name
            if not STATE.busy and fp.exists():
                from PIL import Image
                with Image.open(fp) as im:
                    rot = im.transpose(Image.Transpose.ROTATE_270)
                    rot.save(fp, format="JPEG", quality=int(SETTINGS.get("jpeg_quality", 85)))
                STATE.page_versions[name] = STATE.page_versions.get(name, 1) + 1
                STATE.log(f"Ruotata di 90° la pagina {name}")
            self._send_json({"ok": True})
            return

        if path == "/api/pdf/retry":
            ok = start_job(job_retry_ram_pdf, body.get("name", ""))
            self._send_json({"started": ok}, 202 if ok else 409)
            return

        if path == "/api/pdf/delete":
            name = os.path.basename(body.get("name", ""))
            if not STATE.busy:
                (PDF_DIR / name).unlink(missing_ok=True)
                STATE.pdfs = [p for p in STATE.pdfs if p["name"] != name]
            self._send_json({"ok": True})
            return

        if path == "/api/queue/retry_all":
            QUEUE_WAKE.set()
            self._send_json({"ok": True})
            return

        if path == "/api/queue/retry":
            name = os.path.basename(body.get("name", ""))
            threading.Thread(target=process_queue_once, args=(name,), daemon=True).start()
            self._send_json({"ok": True})
            return

        if path == "/api/queue/delete":
            name = os.path.basename(body.get("name", ""))
            with QUEUE_LOCK:
                (QUEUE_DIR / name).unlink(missing_ok=True)
                (QUEUE_DIR / f"{name}.json").unlink(missing_ok=True)
            STATE.log(f"Rimosso dalla coda persistente: {name}", "warn")
            self._send_json({"ok": True})
            return

        if path == "/api/gpio/identify":
            IDENTIFY_STATE["active"] = bool(body.get("enable", False))
            if IDENTIFY_STATE["active"]:
                IDENTIFY_STATE["last"] = None
            self._send_json({"ok": True, **IDENTIFY_STATE})
            return

        if path == "/api/gpio/simulate":
            pin = str(body.get("pin", "17"))
            kind = body.get("kind", "short")
            execute_trigger(pin, kind, "Simulazione")
            self._send_json({"ok": True})
            return

        if path.split("?")[0] == "/api/buzzer/test":
            import urllib.parse as _up
            _qs_buz = _up.parse_qs(_up.urlparse(getattr(self, "path", "")).query)
            BUZZER.beep(_qs_buz.get("pattern", ["ok"])[0], force=True, theme=_qs_buz.get("theme", [None])[0])
            self._send_json({"ok": True})
            return

        if path == "/api/saned":
            ok, msg = toggle_saned_mode(bool(body.get("enable", False)))
            self._send_json({"ok": ok, "error": "" if ok else msg}, 200 if ok else 409)
            return

        if path == "/api/system/power":
            act = body.get("action", "shutdown")
            if act in ("shutdown", "reboot"):
                trigger_system_power(act)
                self._send_json({"ok": True})
                return

        if path == "/api/wifi/connect":
            try:
                _b = body if isinstance(body, dict) else {}
                _wifi_save_and_connect(_b.get("ssid", ""), _b.get("psk", ""))
                STATE.log(f"Wi-Fi aggiornata: connessione a {_b.get('ssid', '')}...")
                return self._send_json({"ok": True})
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, 400)
        if path == "/api/settings":
            _prev_niash = (SETTINGS.get("niash_fast_warmup"), SETTINGS.get("niash_warmup_sec"))
            for k in (
                "lamp_auto_standby", "lamp_idle_timeout", "niash_fast_warmup",
                "niash_warmup_sec", "auto_contrast", "default_dpi", "default_mode",
                "jpeg_quality", "title_prefix", "paperless_auto_upload", "queue_retry_sec", "paperless_url", "paperless_token",
                "long_press_ms", "buzzer_enabled", "buzzer_pin", "buzzer_passive", "buzzer_freq", "buzzer_theme", "ui_theme", "ui_mode", "ui_accent",
            ):
                if k in body:
                    SETTINGS[k] = body[k]
            if isinstance(body.get("btn_config"), dict):
                SETTINGS["btn_config"] = deep_merge_settings(DEFAULT_SETTINGS, {"btn_config": body["btn_config"]})["btn_config"]
            if "paperless_url" in body or "paperless_token" in body:
                _set_paperless_credentials(
                    body["paperless_url"] if "paperless_url" in body else None,
                    body["paperless_token"] if "paperless_token" in body else None,
                )
            if (SETTINGS.get("niash_fast_warmup"), SETTINGS.get("niash_warmup_sec")) != _prev_niash:
                apply_niash_env()
            save_json_atomic(SETTINGS_FILE, SETTINGS)
            if not SETTINGS.get("buzzer_enabled"):
                BUZZER.close()
            STATE.log("Configurazione aggiornata e salvata", "ok")
            self._send_json({"ok": True})
            return

        if path == "/api/check_patch":
            STATE.patch_info = detect_niash_patch()
            self._send_json(STATE.patch_info)
            return

        if path == "/api/test_paperless":
            self._send_json(_test_paperless_conn(body.get("url"), body.get("token")))
            return
            if not PAPERLESS_URL or not PAPERLESS_TOKEN:
                self._send_json({"ok": False, "error": "URL o Token mancanti"})
                return
            t0 = time.monotonic()
            try:
                req = urllib.request.Request(
                    f"{PAPERLESS_URL}/api/documents/?page_size=1",
                    headers={"Authorization": f"Token {PAPERLESS_TOKEN}", "Accept": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    resp.read()
                ms = int((time.monotonic() - t0) * 1000)
                STATE.log(f"Test Paperless OK ({ms} ms)", "ok")
                self._send_json({"ok": True, "ms": ms})
            except Exception as e:
                STATE.log(f"Test Paperless fallito: {e}", "err")
                self._send_json({"ok": False, "error": str(e)})
            return

        if path == "/api/logs/clear":
            STATE.logs.clear()
            STATE.log("Log puliti")
            self._send_json({"ok": True})
            return

        self.send_error(404)


class ReusableServer(ThreadingHTTPServer):
    allow_reuse_address = True


def main():
    start_gpio_watcher()
    start_idle_watcher()
    start_queue_worker()
    srv = ReusableServer(("0.0.0.0", PORT), Handler)
    STATE.log(
        f"ScanBox avviato su http://0.0.0.0:{PORT} · Patch niash: {'SI' if STATE.patch_info['installed'] else 'NO'} · Coda: {len(STATE.list_queue())}",
        "ok",
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        BUZZER.close()
        SCANNER.close(exit_sane=True)
        srv.server_close()


if __name__ == "__main__":
    main()
