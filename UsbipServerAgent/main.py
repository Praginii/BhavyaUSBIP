import hashlib
"""
BhavyaUSBIP v5.6.2  —  single-file + BhavyaWire Default + Android PC Relay edition
=========================================
USB over Internet - Combined Server & Client Application
Developer: PRAVIN VERMA

Sections (in order):
  1. Imports / constants / logging
  2. Shared helpers      (Firebase auth, RTDB client, usbipd parsers, downloads)
  3. Server side         (UsbManager, CloudflareTunnel)
  4. Client side         (UsbipClient, local USB helpers)
  5. GUI application     (BhavyaApp, splash screen, updater, entry point)

Build:  pyinstaller BhavyaUSBIP.spec
"""

import collections
import email.utils
import json
import logging
import math as _math
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request

try:
    import requests
except ImportError:
    subprocess.check_call([sys.executable, "-m", "pip", "install", "requests", "-q"])
    import requests

import customtkinter as ctk
import winreg
from PIL import Image, ImageDraw
import pystray

from bhavya_engine import (
    BHAVYAWIRE_PORT,
    AndroidRelayBridge,
    BhavyaUsbManager,
    BhavyaWireTunnelBridge,
    get_last_usbdk_error,
    install_usbdk_driver,
    is_usbdk_installed,
    is_usbdk_operational,
    resolve_usb_device_identity,
)

# ══════════════════════════════════════════════════════════════════════════════
# 1. CONSTANTS / LOGGING
# ══════════════════════════════════════════════════════════════════════════════
logging.basicConfig(level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s', datefmt='%H:%M:%S')
_srv_log = logging.getLogger("Server")
_cli_log = logging.getLogger("Client")

APP_DIR = os.path.join(os.getenv("LOCALAPPDATA", os.path.expanduser("~")), "BhavyaUSBIP")
os.makedirs(APP_DIR, exist_ok=True)
SRV_CONFIG_FILE = os.path.join(APP_DIR, "server_config.json")
CLI_CONFIG_FILE = os.path.join(APP_DIR, "client_config.json")

# ══════════════════════════════════════════════════════════════════════════════
# 2. SHARED HELPERS
# ══════════════════════════════════════════════════════════════════════════════
log = logging.getLogger("Common")
NO_WINDOW = 0x08000000

FIREBASE_API_KEY = "AIzaSyBEuwGCKBnaqOs-7z28YFddhvzb4-0elDE"
RTDB_URL         = "https://usbip-c0060-default-rtdb.firebaseio.com"
AUTH_URL         = "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword"
SIGNUP_URL       = "https://identitytoolkit.googleapis.com/v1/accounts:signUp"
REFRESH_URL      = "https://securetoken.googleapis.com/v1/token"

http = requests.Session()


# ─── Firebase auth ────────────────────────────────────────────────────────────
class FirebaseAuth:
    REFRESH_EVERY = 50 * 60

    def __init__(self):
        self.id_token = None
        self.refresh_token = None
        self.uid = None
        self.last_error = ""
        self._lock = threading.Lock()
        self._stop_refresher_evt = None

    def login(self, email_addr, password):
        return self._sign_in(AUTH_URL, email_addr, password)[0]

    def signup(self, email_addr, password):
        return self._sign_in(SIGNUP_URL, email_addr, password)

    def adopt(self, other):
        with self._lock:
            self.id_token = other.id_token
            self.refresh_token = other.refresh_token
            self.uid = other.uid
        self._start_refresher()

    PERMANENT_ERRORS = ("TOKEN_EXPIRED", "USER_DISABLED", "USER_NOT_FOUND", "INVALID_REFRESH_TOKEN",
                        "CREDENTIAL_TOO_OLD_LOGIN_AGAIN", "MISSING_REFRESH_TOKEN", "INVALID_GRANT_TYPE")
    persist_cb = None    # called with the refresh token whenever it changes (keeps the saved session current)
    lost_cb = None       # called once if the session was revoked / the account removed

    def _exchange(self, refresh_token):
        """Swap a refresh token for a fresh ID token -> ('ok', data) | ('invalid', msg) | ('network', msg)."""
        try:
            r = http.post(f"{REFRESH_URL}?key={FIREBASE_API_KEY}",
                          data={"grant_type": "refresh_token", "refresh_token": refresh_token}, timeout=10)
            data = r.json()
        except Exception as e:
            return "network", str(e)
        if isinstance(data, dict) and "id_token" in data:
            return "ok", data
        err = data.get("error", "") if isinstance(data, dict) else ""
        msg = str(err.get("message", "") if isinstance(err, dict) else err)
        code = getattr(r, "status_code", 0)
        if 400 <= code < 500 and code != 429 and any(k in msg for k in self.PERMANENT_ERRORS):
            return "invalid", msg
        return "network", msg or f"HTTP {code}"

    def refresh(self):
        state, data = self._exchange(self.refresh_token)
        if state == "ok":
            new_tok = data.get("refresh_token") or self.refresh_token
            changed = new_tok != self.refresh_token
            with self._lock:
                self.id_token = data["id_token"]
                self.refresh_token = new_tok
            log.info("🔄 Token refreshed")
            if changed and self.persist_cb:
                try: self.persist_cb(new_tok)
                except Exception: pass
            return True
        log.warning("Token refresh %s: %s", "rejected" if state == "invalid" else "failed", data)
        if state == "invalid" and self.lost_cb:             # session truly revoked -> tell the app (once)
            cb, self.lost_cb = self.lost_cb, None
            try: cb()
            except Exception: pass
        return False

    def restore(self, refresh_token):
        """Sign in from a saved refresh token -> 'ok' | 'invalid' (re-login needed) | 'network' (retry)."""
        state, data = self._exchange(refresh_token)
        if state != "ok":
            self.last_error = data
            return state
        uid = data.get("user_id")
        if not uid:
            self.last_error = "no user id in response"
            return "invalid"
        with self._lock:
            self.id_token = data["id_token"]
            self.refresh_token = data.get("refresh_token") or refresh_token
            self.uid = uid
        self.last_error = ""
        self._start_refresher()
        return "ok"

    def stop(self):
        if self._stop_refresher_evt:
            self._stop_refresher_evt.set()

    @property
    def headers(self):
        return {"Authorization": f"Bearer {self.id_token}",
                "Content-Type": "application/json"}

    def _sign_in(self, url, email_addr, password):
        try:
            r = http.post(f"{url}?key={FIREBASE_API_KEY}", json={
                "email": email_addr, "password": password,
                "returnSecureToken": True}, timeout=10)
            data = r.json()
        except Exception as e:
            self.last_error = str(e)
            log.error("Auth error: %s", e)
            return False, self.last_error

        if "idToken" not in data:
            self.last_error = data.get("error", {}).get("message", "Unknown error")
            log.error("Auth failed: %s", self.last_error)
            return False, self.last_error

        with self._lock:
            self.id_token = data["idToken"]
            self.refresh_token = data["refreshToken"]
            self.uid = data["localId"]
        self.last_error = ""
        log.info("✅ Signed in (UID: %s)", self.uid)
        self._start_refresher()
        return True, ""

    def _start_refresher(self):
        self.stop()
        evt = threading.Event()
        self._stop_refresher_evt = evt

        def _loop():
            delay = self.REFRESH_EVERY
            while not evt.wait(delay):
                delay = self.REFRESH_EVERY if self.refresh() else 60

        threading.Thread(target=_loop, daemon=True).start()


# ─── Realtime Database REST client ────────────────────────────────────────────
class RtdbClient:
    def __init__(self, auth):
        self.auth = auth
        self.time_offset = 0.0

    def now(self):
        return time.time() + self.time_offset

    def _note_date(self, r):
        d = http_date_to_epoch(r)
        if d:
            self.time_offset = d - time.time()

    def _request(self, method, path, **kw):
        for attempt in (0, 1):
            url = f"{RTDB_URL}/users/{self.auth.uid}/{path}.json?auth={self.auth.id_token}"
            r = http.request(method, url, headers=self.auth.headers, timeout=10, **kw)
            self._note_date(r)
            if r.status_code == 401 and attempt == 0 and self.auth.refresh():
                continue
            break
        return r

    def get_list(self, path):
        try:
            r = self._request("GET", path)
            if r.status_code != 200:
                log.error("RTDB get %s -> %s %s", path, r.status_code, r.text[:200])
                return []
            data = r.json() or {}
            if not isinstance(data, dict):
                return []
            return [({**v, "_id": k} if isinstance(v, dict) else {"value": v, "_id": k})
                    for k, v in data.items()]
        except Exception as e:
            log.error("get_list(%s) exception: %s", path, e)
            return []

    def get_sub_docs(self, collection, doc_id, sub_col):
        return self.get_list(f"{collection}/{doc_id}/{sub_col}")

    def get_doc(self, collection, doc_id, sub_col, sub_id):
        try:
            r = self._request("GET", f"{collection}/{doc_id}/{sub_col}/{sub_id}")
            if r.status_code == 200:
                d = r.json()
                return d if isinstance(d, dict) else {}
        except Exception as e:
            log.error("get_doc exception: %s", e)
        return None

    def update(self, path, doc_id, data, retries=3):
        for attempt in range(retries):
            try:
                r = self._request("PATCH", f"{path}/{doc_id}", json=data)
                if r.status_code in (200, 201):
                    return True
                log.warning("RTDB update %s/%s attempt %d: %s %s",
                            path, doc_id, attempt + 1, r.status_code, r.text[:200])
            except Exception as e:
                log.warning("RTDB update %s/%s attempt %d: %s", path, doc_id, attempt + 1, e)
            time.sleep(1)
        return False

    def set(self, collection, doc_id, data, merge=True):
        try:
            r = self._request("PATCH" if merge else "PUT", f"{collection}/{doc_id}", json=data)
            if r.status_code in (200, 201):
                return True
            log.error("RTDB set error: %s - %s", r.status_code, r.text[:200])
        except Exception as e:
            log.error("RTDB set exception: %s", e)
        return False

    def set_sub(self, collection, doc_id, sub_col, sub_id, data):
        return self.update(f"{collection}/{doc_id}/{sub_col}", sub_id, data)

    def delete_sub(self, collection, doc_id, sub_col, sub_id):
        try:
            self._request("DELETE", f"{collection}/{doc_id}/{sub_col}/{sub_id}")
        except Exception as e:
            log.warning("delete_sub failed: %s", e)

    def stream(self, path, on_event, should_stop=None):
        """Real-time Firebase RTDB SSE stream; calls on_event(ev_name) on put/patch changes."""
        sess = requests.Session()
        while not (should_stop and should_stop()):
            try:
                url = f"{RTDB_URL}/users/{self.auth.uid}/{path}.json?auth={self.auth.id_token}"
                with sess.get(url, headers={"Accept": "text/event-stream", "Cache-Control": "no-cache"},
                              stream=True, timeout=(10, 45)) as r:
                    if r.status_code == 401:
                        self.auth.refresh()
                        time.sleep(1.0)
                        continue
                    if r.status_code != 200:
                        time.sleep(2.0)
                        continue
                    ev_name = ""
                    for raw_line in r.iter_lines(decode_unicode=True):
                        if should_stop and should_stop():
                            return
                        if raw_line is None:
                            continue
                        line = raw_line.strip()
                        if line.startswith("event:"):
                            ev_name = line[6:].strip()
                        elif line.startswith("data:") and ev_name in ("put", "patch"):
                            on_event(ev_name)
                        elif line.startswith("data:") and ev_name == "auth_revoked":
                            self.auth.refresh()
                            break
                        elif line == "":
                            ev_name = ""
            except Exception:
                if should_stop and should_stop():
                    return
                time.sleep(1.5)

    def listen(self, collection, doc_id, sub_col, callback,
               poll_interval=6, should_stop=None, retry_after=30):
        wake = threading.Event()
        path = f"{collection}/{doc_id}/{sub_col}"
        threading.Thread(
            target=self.stream,
            args=(path, lambda _ev: wake.set()),
            kwargs={"should_stop": should_stop},
            daemon=True,
            name="rtdb-cmd-sse",
        ).start()
        known = {}
        while not (should_stop and should_stop()):
            try:
                docs = self.get_sub_docs(collection, doc_id, sub_col)
                now = time.time()
                present = set()
                for doc in docs:
                    did = doc.get("_id", "")
                    present.add(did)
                    cmd = doc.get("command")
                    if cmd and cmd != "none" and doc.get("command_status") == "pending":
                        key = f"{cmd}:{doc.get('bus_id', '')}"
                        prev = known.get(did)
                        if prev and prev[0] == key and now - prev[1] < retry_after:
                            continue
                        known[did] = (key, now)
                        callback(doc)
                    else:
                        known.pop(did, None)
                for did in list(known):
                    if did not in present:
                        known.pop(did, None)
            except Exception as e:
                log.warning("Listen error: %s", e)
            wake.wait(poll_interval)
            wake.clear()


def _start_usb_hotplug_watcher(on_change, should_stop):
    """Win32 WM_DEVICECHANGE watcher that fires on_change() immediately when a USB device is plugged/unplugged."""
    if os.name != "nt":
        return
    def _run():
        try:
            import ctypes as ct, ctypes.wintypes as wt
            user32 = ct.windll.user32
            k32 = ct.windll.kernel32
            WNDPROC = ct.WINFUNCTYPE(ct.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

            class WNDCLASSEXW(ct.Structure):
                _fields_ = [
                    ("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", WNDPROC),
                    ("cbClsExtra", ct.c_int), ("cbWndExtra", ct.c_int), ("hInstance", wt.HANDLE),
                    ("hIcon", wt.HANDLE), ("hCursor", wt.HANDLE), ("hbrBackground", wt.HANDLE),
                    ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HANDLE),
                ]

            user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
            user32.DefWindowProcW.restype = ct.c_ssize_t
            cls_name = f"BhavyaUsbMon_{threading.get_ident()}"
            last_fire = [0.0]

            def wndproc(hwnd, msg, wp, lp):
                if msg == 0x0219 and wp in (0x0007, 0x8000, 0x8004):
                    now = time.time()
                    if now - last_fire[0] > 0.25:
                        last_fire[0] = now
                        try:
                            on_change()
                        except Exception:
                            pass
                elif msg == 0x0010:
                    user32.DestroyWindow(hwnd)
                    return 0
                elif msg == 0x0002:
                    user32.PostQuitMessage(0)
                    return 0
                return user32.DefWindowProcW(hwnd, msg, wp, lp)

            cb = WNDPROC(wndproc)
            hinst = k32.GetModuleHandleW(None)
            wc = WNDCLASSEXW(cbSize=ct.sizeof(WNDCLASSEXW), lpfnWndProc=cb, hInstance=hinst, lpszClassName=cls_name)
            user32.RegisterClassExW(ct.byref(wc))
            hwnd = user32.CreateWindowExW(0, cls_name, "", 0, 0, 0, 0, 0, None, None, hinst, None)
            if not hwnd:
                return

            def _stopper():
                while not should_stop():
                    time.sleep(0.5)
                try:
                    user32.PostMessageW(hwnd, 0x0010, 0, 0)
                except Exception:
                    pass

            threading.Thread(target=_stopper, daemon=True, name="usb-hotplug-stop").start()
            msg = wt.MSG()
            while user32.GetMessageW(ct.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ct.byref(msg))
                user32.DispatchMessageW(ct.byref(msg))
            user32.UnregisterClassW(cls_name, hinst)
        except Exception as e:
            _srv_log.debug(f"USB hotplug watcher exited: {e}")

    threading.Thread(target=_run, daemon=True, name="usb-hotplug").start()


# ─── Time helpers ─────────────────────────────────────────────────────────────
def http_date_to_epoch(resp):
    try:
        return email.utils.parsedate_to_datetime(resp.headers["Date"]).timestamp()
    except Exception:
        return None


def is_fresh(data, now, max_age):
    try:
        ms = data.get("last_seen_ms")
        if isinstance(ms, (int, float)) and ms > 0:
            return (now - ms / 1000.0) <= max_age
        return (time.time() - float(data.get("last_seen", 0))) <= max_age
    except (TypeError, ValueError):
        return False


# ─── usbipd / usbip parsing ───────────────────────────────────────────────────
_BUSID_RE = re.compile(r"^\d+-\d+(?:\.\d+)*$")
_STATE_RE = re.compile(r"\s+(not shared|shared \(forced\)|shared|attached)\s*$", re.I)


def parse_usbipd_list(output):
    devices, in_connected = [], False
    for line in output.splitlines():
        s = line.strip()
        if s.startswith("Connected:"):
            in_connected = True
            continue
        if s.startswith("Persisted:"):
            in_connected = False
            continue
        if not in_connected or not s or s.startswith("BUSID"):
            continue
        parts = s.split()
        if len(parts) < 3 or not _BUSID_RE.match(parts[0]):
            continue
        rest = s[len(parts[0]):].strip()
        vid_pid = parts[1]
        rest = rest[len(vid_pid):].strip()
        m = _STATE_RE.search(" " + rest)
        if m:
            token = m.group(1).lower()
            state = ("not_shared" if token == "not shared"
                     else "attached" if token == "attached" else "shared")
            name = (" " + rest)[:m.start()].strip()
        else:
            state, name = "not_shared", rest
        devices.append({"bus_id": parts[0], "vid_pid": vid_pid,
                        "name": name or "USB Device", "state": state})
    return devices


_PORT_RE = re.compile(r"^\s*Port\s+(\d+)\s*:", re.I)
_URL_RE  = re.compile(r"usbip://([^/\s]+)/(\S+)", re.I)


def parse_usbip_port(output):
    result, current = [], None
    for line in output.splitlines():
        m = _PORT_RE.match(line)
        if m:
            current = int(m.group(1))
            continue
        u = _URL_RE.search(line)
        if u and current is not None:
            result.append({"port": current, "remote": u.group(1), "bus_id": u.group(2)})
    return result


def download_file(url, dest, timeout=60):
    tmp = dest + ".part"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp, open(tmp, "wb") as f:
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                f.write(chunk)
        if os.path.getsize(tmp) < 1024:
            raise IOError("downloaded file is suspiciously small")
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return dest


# ══════════════════════════════════════════════════════════════════════════════
# 3. SERVER SIDE
# ══════════════════════════════════════════════════════════════════════════════
def get_usbipd_path():
    found = shutil.which("usbipd")
    if found:
        return found
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432"),
                 r"C:\Program Files", r"C:\Program Files (x86)"):
        if base:
            p = os.path.join(base, "usbipd-win", "usbipd.exe")
            if os.path.isfile(p):
                return p
    return "usbipd"


def get_cloudflared_path():
    """Find cloudflared.exe from bundled app directory, AppData, Program Files, or PATH.
    If found in app dir but not AppData, copies to AppData for cache/consistency.
    Never attempts download if a local binary is found anywhere.
    """
    candidates = []

    # 1. Directory of current executable (e.g. C:\Program Files\BhavyaUSBIP\cloudflared.exe)
    if getattr(sys, 'frozen', False):
        exe_dir = os.path.dirname(sys.executable)
        candidates.append(os.path.join(exe_dir, "cloudflared.exe"))
        candidates.append(os.path.join(exe_dir, "_internal", "cloudflared.exe"))

    # 2. PyInstaller _MEIPASS folder (if bundled as onefile/datas)
    if hasattr(sys, '_MEIPASS'):
        candidates.append(os.path.join(sys._MEIPASS, "cloudflared.exe"))

    # 3. Source script directory
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(script_dir, "cloudflared.exe"))

    # 4. AppData directory
    local_path = os.path.join(APP_DIR, "cloudflared.exe")
    candidates.append(local_path)

    # 5. Common Program Files locations
    candidates.extend([
        r"C:\Program Files\BhavyaUSBIP\cloudflared.exe",
        r"C:\Program Files (x86)\BhavyaUSBIP\cloudflared.exe",
        r"C:\Program Files\cloudflared\cloudflared.exe",
        r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
    ])

    # 6. Check system PATH
    which_cf = shutil.which("cloudflared")
    if which_cf:
        candidates.append(which_cf)

    # Test each candidate
    for p in candidates:
        if p and os.path.isfile(p) and os.path.getsize(p) > 1000000:
            if os.path.abspath(p) != os.path.abspath(local_path) and not os.path.exists(local_path):
                try:
                    shutil.copy2(p, local_path)
                except Exception:
                    pass
            return p

    # Absolute fallback only if not bundled anywhere
    _srv_log.info("cloudflared not found locally, attempting download (~30 MB)...")
    try:
        download_file("https://github.com/cloudflare/cloudflared/releases/latest/"
                      "download/cloudflared-windows-amd64.exe", local_path, timeout=120)
        _srv_log.info("✅ cloudflared.exe downloaded to %s", local_path)
        return local_path
    except Exception as e:
        _srv_log.error("Failed to download cloudflared: %s", e)
        return None


class UsbManager:
    _STATE_TO_STATUS = {"attached": "in_use", "shared": "shared", "not_shared": "available"}

    def list_devices(self):
        """-> list of devices ([] = none / usbipd missing), or None when usbipd failed this time (transient)."""
        try:
            result = subprocess.run([get_usbipd_path(), "list"], capture_output=True, text=True,
                                    timeout=10, creationflags=NO_WINDOW)
            if result.returncode != 0:
                _srv_log.warning(f"usbipd list failed (code {result.returncode})")
                return None
            return self._parse(result.stdout)
        except FileNotFoundError:
            _srv_log.warning("❌ usbipd not found!")
            return []
        except Exception as e:
            _srv_log.error(f"USB list error: {e}")
            return None

    def _parse(self, output):
        out = []
        for d in parse_usbipd_list(output):
            name = d["name"]
            cat = ""
            vp = d.get("vid_pid", "")
            if ":" in vp:
                try:
                    vid_s, pid_s = vp.split(":", 1)
                    name, cat = resolve_usb_device_identity(
                        int(vid_s, 16), int(pid_s, 16), usb_name=name
                    )
                except ValueError:
                    pass
            out.append({
                "bus_id": d["bus_id"], "vid_pid": vp,
                "name": name, "category": cat,
                "status": self._STATE_TO_STATUS.get(d["state"], "available"),
            })
        return out

    def bind(self, bus_id):
        try:
            r = subprocess.run([get_usbipd_path(), "bind", "-b", bus_id, "--force"],
                               capture_output=True, text=True,
                               creationflags=NO_WINDOW, timeout=15)
            if r.returncode != 0:
                _srv_log.error(f"Bind failed ({bus_id}): {(r.stderr or r.stdout).strip()}")
            return r.returncode == 0
        except Exception as e:
            _srv_log.error(f"Bind error: {e}")
            return False

    def unbind(self, bus_id):
        try:
            for attempt in range(3):
                r = subprocess.run([get_usbipd_path(), "unbind", "-b", bus_id],
                                   capture_output=True, text=True,
                                   creationflags=NO_WINDOW, timeout=15)
                if r.returncode == 0:
                    return True
                msg = (r.stderr + r.stdout).strip()
                if "not shared" in msg.lower():
                    return True
                _srv_log.error(f"Unbind attempt {attempt+1} failed: {msg}")
                time.sleep(2)
            return False
        except Exception as e:
            _srv_log.error(f"Unbind error: {e}")
            return False

    def unbind_all(self):
        for dev in (self.list_devices() or []):
            if dev["status"] in ("shared", "in_use"):
                self.unbind(dev["bus_id"])


_TUNNEL_RE = re.compile(r"https://([a-z0-9-]+)\.trycloudflare\.com")

# ─── LAN Beacon (mDNS-style UDP broadcast, no Bonjour/Avahi needed) ──────────
_LAN_BEACON_PORT  = 55765        # UDP multicast port for BhavyaUSBIP discovery
_LAN_BEACON_GROUP = "239.255.1.1"  # Link-local multicast address

def _start_lan_beacon(comp_id: str, comp_name: str, tunnel_url: str,
                       local_ip: str, engine: str, stop_event):
    """Broadcast BhavyaUSBIP server presence on LAN via UDP multicast.
    
    Sends a JSON beacon every 10 seconds so clients on the same LAN
    can discover the server without entering its IP or tunnel URL.
    Compatible with VirtualHere's mDNS-discovery pattern (DNSAPI/DnsServiceRegister).
    """
    import struct
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    sock.settimeout(1)
    beacon = {
        "app": "BhavyaUSBIP",
        "comp_id": comp_id,
        "comp_name": comp_name,
        "tunnel_url": tunnel_url,
        "local_ip": local_ip,
        "engine": engine,
        "port": 7575 if engine == "virtualhere" else 3240,
        "version": VERSION,
    }
    _srv_log.info(f"LAN beacon started → {_LAN_BEACON_GROUP}:{_LAN_BEACON_PORT}")
    while not stop_event.is_set():
        try:
            beacon["tunnel_url"] = tunnel_url   # update live
            msg = __import__("json").dumps(beacon).encode()
            sock.sendto(msg, (_LAN_BEACON_GROUP, _LAN_BEACON_PORT))
        except Exception:
            pass
        stop_event.wait(10)
    sock.close()
    _srv_log.info("LAN beacon stopped.")

def _listen_lan_beacon(on_found, stop_event):
    """Listen for BhavyaUSBIP server beacons on LAN.
    
    Calls on_found(beacon_dict) when a new server is discovered.
    Runs in a daemon thread on the client side.
    """
    import struct
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    except AttributeError:
        pass    # SO_REUSEPORT not available on older Windows
    sock.bind(("", _LAN_BEACON_PORT))
    mreq = struct.pack("4sL", socket.inet_aton(_LAN_BEACON_GROUP), socket.INADDR_ANY)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    sock.settimeout(2)
    _cli_log.info(f"LAN beacon listener active on {_LAN_BEACON_GROUP}:{_LAN_BEACON_PORT}")
    while not stop_event.is_set():
        try:
            data, addr = sock.recvfrom(1024)
            beacon = __import__("json").loads(data.decode())
            if beacon.get("app") == "BhavyaUSBIP":
                beacon["_lan_ip"] = addr[0]
                on_found(beacon)
        except socket.timeout:
            continue
        except Exception:
            pass
    sock.close()
    _cli_log.info("LAN beacon listener stopped.")



# ─── VirtualHere Dual-Engine Helper ──────────────────────────────────────────
def get_vh_server_path():
    """Find vhusbdwin64.exe from bundled app dir, prereqs/vh, or PATH."""
    candidates = []
    if getattr(sys, 'frozen', False):
        exe_dir = os.path.dirname(sys.executable)
        candidates.extend([
            os.path.join(exe_dir, "vh", "vhusbdwin64.exe"),
            os.path.join(exe_dir, "_internal", "vh", "vhusbdwin64.exe"),
            os.path.join(exe_dir, "prereqs", "vh", "vhusbdwin64.exe"),
            os.path.join(exe_dir, "vhusbdwin64.exe"),
        ])
    base_dir = os.path.dirname(os.path.abspath(__file__))
    candidates.extend([
        os.path.join(base_dir, "prereqs", "vh", "vhusbdwin64.exe"),
        os.path.join(base_dir, "vh", "vhusbdwin64.exe"),
        os.path.join(APP_DIR, "vh", "vhusbdwin64.exe"),
        r"C:\Program Files\BhavyaUSBIP\prereqs\vh\vhusbdwin64.exe",
        r"C:\Program Files\VirtualHere\vhusbdwin64.exe",
    ])
    for p in candidates:
        if os.path.isfile(p):
            return p
    return shutil.which("vhusbdwin64.exe") or ""


def get_vh_client_path():
    """Find vhui64.exe from bundled app dir, prereqs/vh, or PATH."""
    candidates = []
    if getattr(sys, 'frozen', False):
        exe_dir = os.path.dirname(sys.executable)
        candidates.extend([
            os.path.join(exe_dir, "vh", "vhui64.exe"),
            os.path.join(exe_dir, "_internal", "vh", "vhui64.exe"),
            os.path.join(exe_dir, "prereqs", "vh", "vhui64.exe"),
            os.path.join(exe_dir, "vhui64.exe"),
        ])
    base_dir = os.path.dirname(os.path.abspath(__file__))
    candidates.extend([
        os.path.join(base_dir, "prereqs", "vh", "vhui64.exe"),
        os.path.join(base_dir, "vh", "vhui64.exe"),
        os.path.join(APP_DIR, "vh", "vhui64.exe"),
        r"C:\Program Files\BhavyaUSBIP\prereqs\vh\vhui64.exe",
        r"C:\Program Files\VirtualHere\vhui64.exe",
    ])
    for p in candidates:
        if os.path.isfile(p):
            return p
    return shutil.which("vhui64.exe") or ""


class VirtualHereEngine:
    """Manages VirtualHere USB Server and Client processes, IPC automation and auto-mounting."""
    def __init__(self):
        self.server_proc = None
        self.client_proc = None
        self._hub_added = set()

    def start_server(self, port=7575):
        srv_exe = get_vh_server_path()
        if not srv_exe or not os.path.isfile(srv_exe):
            _srv_log.warning("VirtualHere server binary not found.")
            return False
        if self.server_proc and self.server_proc.poll() is None:
            return True
        try:
            self.server_proc = subprocess.Popen([srv_exe], creationflags=NO_WINDOW)
            _srv_log.info(f"⚡ VirtualHere USB Server started (PID {self.server_proc.pid}, port {port})")
            return True
        except Exception as e:
            _srv_log.error(f"Failed to start VirtualHere Server: {e}")
            return False

    def stop_server(self):
        if self.server_proc:
            try:
                self.server_proc.terminate()
                self.server_proc.wait(timeout=2)
            except Exception:
                try: self.server_proc.kill()
                except Exception: pass
            self.server_proc = None
            _srv_log.info("VirtualHere USB Server stopped.")

    def ensure_client_running(self):
        cli_exe = get_vh_client_path()
        if not cli_exe or not os.path.isfile(cli_exe):
            return False
        try:
            r = subprocess.run([cli_exe, "-t", "PING"], capture_output=True, text=True, timeout=2, creationflags=NO_WINDOW)
            if r.returncode == 0:
                return True
        except Exception:
            pass
        try:
            self.client_proc = subprocess.Popen([cli_exe, "-r"], creationflags=NO_WINDOW)
            time.sleep(1)
            return True
        except Exception as e:
            _cli_log.error(f"Failed to launch VirtualHere Client: {e}")
            return False

    def ipc_command(self, cmd_str, timeout=5):
        cli_exe = get_vh_client_path()
        if not cli_exe or not os.path.isfile(cli_exe):
            return ""
        try:
            self.ensure_client_running()
            r = subprocess.run([cli_exe, "-t", cmd_str], capture_output=True, text=True, timeout=timeout, creationflags=NO_WINDOW)
            return (r.stdout or r.stderr or "").strip()
        except Exception as e:
            _cli_log.error(f"VirtualHere IPC error ({cmd_str}): {e}")
            return ""

    def add_manual_hub(self, address):
        res = self.ipc_command(f"MANUAL HUB ADD,{address}")
        self._hub_added.add(address)
        return res

    def remove_manual_hub(self, address):
        res = self.ipc_command(f"MANUAL HUB REMOVE,{address}")
        self._hub_added.discard(address)
        return res

    def use_device(self, dev_address):
        return self.ipc_command(f"USE,{dev_address}")

    def stop_using(self, dev_address):
        return self.ipc_command(f"STOP USING,{dev_address}")

    def auto_use_all(self):
        return self.ipc_command("AUTO USE ALL")

    def get_devices_list(self):
        """Parse VirtualHere LIST IPC response into structured device dicts.
        
        VH LIST output format (per device):
          <name> (<vh_address>)
            Vendor ID: 0xXXXX, Product ID: 0xXXXX
            Status: <status>
        
        Returns list of dicts: {name, address, vid_pid, status}
        """
        raw = self.ipc_command("LIST", timeout=8)
        if not raw:
            return []
        devices = []
        current = {}
        for line in raw.splitlines():
            line = line.strip()
            # Device header: "Device Name (server.1)"
            m = re.match(r"^(.+?)\s+\(([^)]+)\)$", line)
            if m and "." in m.group(2):
                if current:
                    devices.append(current)
                current = {"name": m.group(1).strip(), "address": m.group(2).strip(),
                           "vid_pid": "", "status": "available", "bus_id": m.group(2).strip()}
            elif current:
                if "Vendor ID:" in line or "Product ID:" in line:
                    # Extract VID:PID
                    vid = re.search(r"Vendor ID:\s*(0x[0-9a-fA-F]+)", line)
                    pid = re.search(r"Product ID:\s*(0x[0-9a-fA-F]+)", line)
                    if vid and pid:
                        current["vid_pid"] = f"{vid.group(1)}:{pid.group(1)}"
                elif line.lower().startswith("status:"):
                    st = line.split(":", 1)[1].strip().lower()
                    current["status"] = "in_use" if "in use" in st else ("shared" if "available" in st else st)
        if current:
            devices.append(current)
        _srv_log.info(f"VirtualHere LIST parsed: {len(devices)} devices")
        return devices

    def sync_devices_to_firebase(self, db, comp_id, lock=None):
        """Publish VirtualHere device list to Firebase RTDB (mirrors usbipd sync_usb).
        
        Reads VH device list via IPC, pushes each device to
        users/<uid>/computers/<comp_id>/usb_devices/<bus_id_safe>/
        
        Args:
            db:      RtdbClient instance with active auth
            comp_id: sanitised computer ID string
            lock:    optional threading.Lock to guard writes (same _usb_sync_lock)
        """
        devices = self.get_devices_list()
        if not devices:
            return
        ctx = lock if lock else __import__('contextlib').nullcontext()
        for dev in devices:
            did = re.sub(r'[^a-zA-Z0-9_]', '_', dev.get("bus_id", "vh_dev"))
            payload = {
                "name":           dev.get("name", "USB Device"),
                "bus_id":         dev.get("bus_id", ""),
                "vid_pid":        dev.get("vid_pid", ""),
                "status":         dev.get("status", "available"),
                "command":        "none",
                "command_status": "done",
                "engine":         "virtualhere",
            }
            try:
                with ctx:
                    db.set_sub("computers", comp_id, "usb_devices", did, payload)
            except Exception as e:
                _srv_log.warning(f"VH Firebase sync error for {did}: {e}")
        _srv_log.info(f"VH: synced {len(devices)} devices to Firebase (comp={comp_id})")

    def connect_to_server(self, tunnel_url, local_ip=""):
        """Point VH client at a remote server via Cloudflare tunnel or LAN IP.
        
        Uses MANUAL HUB ADD with the tunnel hostname:port.
        Falls back to local_ip on LAN if tunnel is empty.
        
        Args:
            tunnel_url: Cloudflare tunnel URL e.g. 'https://abc.trycloudflare.com'
            local_ip:   LAN IP as fallback e.g. '192.168.1.5'
        """
        if not self.ensure_client_running():
            _cli_log.warning("VH client not running; cannot connect to hub.")
            return False
        # Parse hostname from tunnel URL for MANUAL HUB ADD
        address = ""
        if tunnel_url:
            m = re.match(r"https?://([^/]+)", tunnel_url)
            if m:
                address = m.group(1) + ":7575"
        if not address and local_ip:
            address = f"{local_ip}:7575"
        if not address:
            _cli_log.warning("VH connect_to_server: no valid address")
            return False
        # Remove stale hubs before adding new
        for old in list(self._hub_added):
            if old != address:
                self.remove_manual_hub(old)
        result = self.add_manual_hub(address)
        _cli_log.info(f"VH: connected to hub {address} → {result or 'ok'}")
        return True


class CloudflareTunnel:
    def __init__(self):
        self.process = None
        self.url = None

    def alive(self):
        return self.process is not None and self.process.poll() is None

    def start(self, port=3240):
        self.stop()
        cf = self._find()
        if not cf:
            _srv_log.warning("⚠️  cloudflared not found - LAN only")
            return None
        try:
            proc = subprocess.Popen(
                [cf, "tunnel", "--url", f"tcp://localhost:{port}", "--no-autoupdate"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                creationflags=NO_WINDOW)
            self.process = proc
            event = threading.Event()
            threading.Thread(target=self._read, args=(proc, event), daemon=True).start()
            event.wait(timeout=20)
            if not self.url:
                _srv_log.warning("Tunnel did not report a URL in time")
                self.stop()
            return self.url
        except Exception as e:
            _srv_log.error(f"Tunnel error: {e}")
            self.stop()
            return None

    def _find(self):
        return get_cloudflared_path()

    def _read(self, proc, event):
        for line in proc.stdout:
            for sub in _TUNNEL_RE.findall(line):
                if sub != "api" and proc is self.process and not self.url:
                    self.url = f"https://{sub}.trycloudflare.com"
                    _srv_log.info(f"🌐 Tunnel: {self.url}")
                    event.set()

    def stop(self):
        proc, self.process, self.url = self.process, None, None
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


# ══════════════════════════════════════════════════════════════════════════════
# 4. CLIENT SIDE
# ══════════════════════════════════════════════════════════════════════════════
def install_usbip_client():
    try:
        candidates = [
            os.path.join(os.path.dirname(sys.executable), "prereqs", "usbip_installer.exe"),
            os.path.join(os.path.dirname(sys.executable), "usbip_installer.exe"),
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "prereqs", "usbip_installer.exe"),
            os.path.join(APP_DIR, "usbip_installer.exe"),
        ]
        exe_path = None
        for c in candidates:
            if os.path.isfile(c) and os.path.getsize(c) > 1000000:
                exe_path = c
                break

        if exe_path:
            _cli_log.info(f"Running bundled usbip installer: {exe_path}")
            subprocess.run([exe_path, "/VERYSILENT"], check=True, creationflags=NO_WINDOW)
            return True

        _cli_log.info("📥 Downloading usbip client driver...")
        req_obj = urllib.request.Request(
            "https://api.github.com/repos/vadimgrn/usbip-win2/releases/latest")
        with urllib.request.urlopen(req_obj, timeout=20) as response:
            data = json.loads(response.read().decode())
        download_url = next((a["browser_download_url"] for a in data.get("assets", [])
                             if a["name"].endswith(".exe")), None)
        if not download_url:
            return False
        exe_path = os.path.join(APP_DIR, "usbip_installer.exe")
        download_file(download_url, exe_path, timeout=120)
        subprocess.run([exe_path, "/VERYSILENT"], check=True, creationflags=NO_WINDOW)
        return True
    except Exception as e:
        _cli_log.error(f"Install error: {e}")
        return False


def get_usbip_path():
    found = shutil.which("usbip")
    if found:
        return found
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432"),
                 r"C:\Program Files", r"C:\Program Files (x86)"):
        if base:
            p = os.path.join(base, "USBip", "usbip.exe")
            if os.path.exists(p):
                return p
    return None


def ensure_cloudflared():
    return get_cloudflared_path()


def _kill(proc):
    if proc and proc.poll() is None:
        try:
            proc.kill()
        except Exception:
            pass


def _write_vhci_fix_bat():
    bat = (
        '@echo off\n'
        'echo Fixing USB/IP Virtual Host Controllers...\n'
        'powershell -NoProfile -ExecutionPolicy Bypass -Command "$devices = Get-PnpDevice -Class USB '
        "| Where-Object { $_.FriendlyName -match 'USBip 3.X' }; foreach ($dev in $devices) "
        '{ pnputil /remove-device $dev.InstanceId }"\n'
        '"C:\\Program Files\\USBip\\devnode.exe" install "C:\\Program Files\\USBip\\usbip2_ude.inf"\n'
        'echo Done! Please restart Client Agent.\npause\n')
    desktop = os.path.join(os.path.expanduser("~"), "Desktop")
    folder = desktop if os.path.isdir(desktop) else APP_DIR
    path = os.path.join(folder, "Fix-USBIP-Drivers.bat")
    try:
        with open(path, "w") as f:
            f.write(bat)
        return path
    except OSError as e:
        _cli_log.error(f"Could not write fix tool: {e}")
        return None


class UsbipClient:
    def __init__(self):
        self.active_tunnels = {}

    @staticmethod
    def _get_free_port():
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def attach(self, host, bus_id, engine="usbip",
               relay_peer_id="", relay_token="", relay_port=BHAVYAWIRE_PORT):
        usbip_cmd = get_usbip_path()
        if not usbip_cmd:
            _cli_log.warning("⚠️ usbip client not found! Auto-installing...")
            if not install_usbip_client() and not get_usbip_path():
                _cli_log.error("❌ Install failed!")
                return False
            usbip_cmd = get_usbip_path() or "usbip"

        host = host.replace("https://", "").replace("http://", "").strip("/")
        key = (host, bus_id)
        if key in self.active_tunnels:
            state = self.check(host, bus_id)
            if state is not False:
                return state is True
            _cli_log.info("Stale connection record found - re-attaching")
            self.detach(bus_id, host)                      # it died: clean up and attach again (was: returned True!)

        cf_proc = None
        bw_bridge = None
        if engine == "android_relay":
            if not relay_peer_id or not relay_token:
                _cli_log.error("❌ Android relay peer credentials missing")
                return False
            bw_bridge = AndroidRelayBridge(
                remote_host=host,
                peer_id=relay_peer_id,
                secret=relay_token,
                remote_port=int(relay_port or BHAVYAWIRE_PORT),
                cf_path=ensure_cloudflared() or "",
            )
            if not bw_bridge.start():
                _cli_log.error(f"❌ Android relay bridge could not reach {host or 'PC tunnel'}")
                return False
            host_to_connect, attach_port = "127.0.0.1", bw_bridge.local_port
        elif engine == "bhavyawire":
            bw_bridge = BhavyaWireTunnelBridge(
                remote_host=host,
                remote_port=BHAVYAWIRE_PORT,
                cf_path=ensure_cloudflared() or "",
                usbip_cmd=usbip_cmd,
            )
            if not bw_bridge.start():
                _cli_log.error(f"❌ BhavyaWire bridge could not connect to {host}")
                return False
            host_to_connect, attach_port = "127.0.0.1", bw_bridge.local_port
        elif "trycloudflare.com" in host:
            cf = ensure_cloudflared()
            if not cf:
                return False
            port = self._get_free_port()
            cf_proc = subprocess.Popen(
                [cf, "access", "tcp", "--hostname", host, "--url", f"localhost:{port}"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
            for _ in range(20):
                if cf_proc.poll() is not None:
                    break
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=1):
                        break
                except OSError:
                    time.sleep(0.5)
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    pass
            except OSError:
                _cli_log.error(f"❌ Tunnel port {port} did not open.")
                _kill(cf_proc)
                return False
            host_to_connect, attach_port = "127.0.0.1", port
        else:
            host_to_connect, attach_port = host, 3240

        remote = f"{host_to_connect}:{attach_port}"
        proc = None
        try:
            cmd = [usbip_cmd, "--tcp-port", str(attach_port),
                   "attach", "--once", "-r", host_to_connect, "-b", bus_id]
            proc = subprocess.Popen(cmd, shell=False, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, text=True, creationflags=NO_WINDOW)
            # usbip can stay running during an import. Only the VHCI port confirms it.
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if proc.poll() not in (None, 0):
                    err = proc.communicate()[1] or ""
                    if "Multiple instances of VHCI" in err:
                        _cli_log.error("VHCI repair tool: %s", _write_vhci_fix_bat())
                    raise RuntimeError(f"usbip exited {proc.returncode}: {err}")
                if self._has_port(remote, bus_id):
                    self.active_tunnels[key] = {
                        "procs": [p for p in (proc, cf_proc) if p],
                        "cf": cf_proc, "bw_bridge": bw_bridge, "remote": remote,
                    }
                    _cli_log.info("Verified USB/IP import %s from %s (%s)", bus_id, host, engine)
                    return True
                time.sleep(0.4)
            raise TimeoutError(f"No imported USB/IP port for {remote}/{bus_id}")
        except Exception as e:
            _cli_log.error(f"Attach error: {e}")
            _kill(proc)
            _kill(cf_proc)
            if bw_bridge:
                bw_bridge.stop()
            return False

    def _has_port(self, remote, bus_id):
        ports = self.imported_ports()
        if ports is None:
            return None
        return any(p["remote"] == remote and p["bus_id"] == bus_id for p in ports)

    def imported_ports(self):
        """Ports currently imported by usbip -> list, or None when it cannot be determined reliably."""
        usbip_cmd = get_usbip_path()
        if not usbip_cmd:
            return None
        try:
            res = subprocess.run([usbip_cmd, "port"], shell=False, capture_output=True,
                                 text=True, timeout=10, creationflags=NO_WINDOW)
        except Exception:
            return None
        if res.returncode != 0:
            return None
        ports = parse_usbip_port(res.stdout)
        if not ports and re.search(r"^\s*Port\s+\d+\s*:", res.stdout, re.M | re.I):
            return None                                 # there ARE ports but the format was not understood
        return ports

    def _imported_ports(self):
        return self.imported_ports() or []

    def check(self, host, bus_id):
        """Is the link for (host, bus_id) still up?  True = alive, False = definitely lost, None = can't tell."""
        host = (host or "").replace("https://", "").replace("http://", "").strip("/")
        rec = self.active_tunnels.get((host, bus_id))
        if rec is None:
            return False
        cf = rec.get("cf")
        if cf is not None and cf.poll() is not None:    # the cloudflared proxy died -> link is gone
            return False
        bw = rec.get("bw_bridge")
        if bw is not None and not bw.alive():
            return False
        return self._has_port(rec["remote"], bus_id)

    def _detach_port(self, port):
        usbip_cmd = get_usbip_path()
        if not usbip_cmd:
            return False
        r = subprocess.run([usbip_cmd, "detach", "-p", str(port)], shell=False,
                           capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW)
        return r.returncode == 0

    def detach(self, bus_id, host=None):
        try:
            host = host.replace("https://", "").replace("http://", "").strip("/") if host else None
            keys = [k for k in self.active_tunnels
                    if k[1] == bus_id and (host is None or k[0] == host)]
            if host is not None and not keys:
                return False
            remotes = {self.active_tunnels[k]["remote"] for k in keys}
            for p in self._imported_ports():
                if p["bus_id"] != bus_id:
                    continue
                if remotes and p["remote"] not in remotes:
                    continue
                self._detach_port(p["port"])
            for k in keys:
                rec = self.active_tunnels.pop(k)
                for proc in rec["procs"]:
                    _kill(proc)
                if rec.get("bw_bridge"):
                    rec["bw_bridge"].stop()
            return True
        except Exception as e:
            _cli_log.error(f"Detach failed: {e}")
            return False

    def detach_all(self):
        try:
            for p in self._imported_ports():
                if self._detach_port(p["port"]):
                    _cli_log.info(f"⏏️  Detached port {p['port']}")
        except Exception as e:
            _cli_log.warning(f"detach_all error: {e}")
        for k in list(self.active_tunnels):
            rec = self.active_tunnels.pop(k)
            for proc in rec["procs"]:
                _kill(proc)
            if rec.get("bw_bridge"):
                rec["bw_bridge"].stop()


def get_local_devices():
    try:
        result = subprocess.run([get_usbipd_path(), "list"], capture_output=True, text=True,
                                timeout=10, creationflags=NO_WINDOW)
    except Exception as e:
        _cli_log.error(f"usbipd list error: {e}")
        return []
    devices = []
    for d in parse_usbipd_list(result.stdout):
        low = d["name"].lower()
        if "hub" in low or "host controller" in low:
            continue
        bound = d["state"] in ("shared", "attached")
        devices.append({"instance_id": d["bus_id"], "description": d["name"],
                        "manufacturer": d["vid_pid"],
                        "status": "Disabled (Bound to USBIP)" if bound else "Enabled (Local)"})
    return devices


def toggle_local_device(bus_id, enable=True):
    args = [get_usbipd_path(), "unbind" if enable else "bind", "-b", bus_id]
    if not enable:
        args.append("--force")
    try:
        res = subprocess.run(args, capture_output=True, text=True,
                             creationflags=NO_WINDOW, timeout=20)
        return res.returncode == 0
    except Exception as e:
        _cli_log.error(f"toggle_local_device error: {e}")
        return False


def _load_json(path):
    try:
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as e:
        logging.getLogger("Common").warning(f"Config unreadable: {e}")
    return {}

def _save_json(path, cfg):
    safe = {k: v for k, v in cfg.items() if k != "password"}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(safe, f, indent=2)
    os.replace(tmp, path)

def load_srv_cfg():      return _load_json(SRV_CONFIG_FILE)
def save_srv_cfg(cfg):   _save_json(SRV_CONFIG_FILE, cfg)
def load_cli_cfg():      return _load_json(CLI_CONFIG_FILE)
def save_cli_cfg(cfg):   _save_json(CLI_CONFIG_FILE, cfg)


# ─── Persistent sign-in ───────────────────────────────────────────────────────
# Only the Firebase *refresh token* is stored, encrypted with Windows DPAPI (usable only by this Windows
# user on this PC). The password is never written to disk. The file is deleted on an explicit sign-out.
SESSION_FILE = os.path.join(APP_DIR, "session.dat")

def _dpapi(data, protect):
    """Windows DPAPI wrapper -> bytes, or None when unavailable / failed."""
    try:
        import ctypes
        from ctypes import wintypes

        class _BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        buf = ctypes.create_string_buffer(data, len(data))
        blob_in = _BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        blob_out = _BLOB()
        fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
        if not fn(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
            return None
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            kernel32.LocalFree(blob_out.pbData)
    except Exception:
        return None

def save_session(email, computer_name, uid, refresh_token):
    try:
        import base64
        enc = _dpapi((refresh_token or "").encode("utf-8"), True)
        if not enc:
            return False
        _save_json(SESSION_FILE, {"v": 1, "email": email, "computer_name": computer_name, "uid": uid,
                                  "token": base64.b64encode(enc).decode("ascii")})
        return True
    except Exception:
        return False

def load_session():
    try:
        import base64
        d = _load_json(SESSION_FILE)
        if not d.get("token") or not d.get("email"):
            return None
        raw = _dpapi(base64.b64decode(d["token"]), False)
        if not raw:
            return None
        d["refresh_token"] = raw.decode("utf-8")
        return d
    except Exception:
        return None

def clear_session():
    try: os.remove(SESSION_FILE)
    except OSError: pass

def _primary_ip():
    """IP of the network adapter this PC really uses (gethostbyname often returns a virtual adapter)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))                  # no packet is sent; it only selects the interface
            return s.getsockname()[0]
    except Exception:
        try: return socket.gethostbyname(socket.gethostname())
        except Exception: return "127.0.0.1"

def _clean_id(name: str) -> str:
    raw_name = (name or socket.gethostname()).strip()
    cleaned = re.sub(r'[^a-zA-Z0-9_]', '_', raw_name.lower())
    cleaned = re.sub(r'_+', '_', cleaned).strip('_')
    if cleaned:
        return cleaned
    # Non-ASCII or special-character machine name fallback with hash to prevent ID collision
    h = hashlib.md5(raw_name.encode('utf-8', errors='ignore')).hexdigest()[:6]
    return f"pc_{h}"

ServerAuth = ClientAuth = FirebaseAuth
ServerFirestore = ClientFirestore = RtdbClient

# ══════════════════════════════════════════════════════════════════════════════
# 5. GUI APPLICATION
# ══════════════════════════════════════════════════════════════════════════════
APP_NAME  = "BhavyaUSBIP"
VERSION   = "5.6.2"
DEVELOPER = "PRAVIN VERMA"
WEB_URL   = "https://usbip-c0060.web.app"
GITHUB_REPO_URL   = "https://github.com/Praginii/BhavyaUSBIP"
GITHUB_ISSUES_URL = "https://github.com/Praginii/BhavyaUSBIP/issues/new/choose"
REG_NAME  = "BhavyaUSBIP"
REG_KEY   = r"Software\Microsoft\Windows\CurrentVersion\Run"

# ── Design tokens (Light, Dark) ────────────────────────────────────────────────
BG        = ("#F3F5F9", "#0B0E14")
SIDEBAR   = ("#FFFFFF", "#0F131B")
PANEL     = ("#FFFFFF", "#141922")
PANEL_ALT = ("#F1F4F9", "#1A202B")
BORDER    = ("#E2E8F0", "#242C3A")
HOVER     = ("#EDF1F7", "#1C2330")
ENTRY_BG  = ("#F8FAFC", "#0F131B")
TEXT      = ("#0F172A", "#E8EDF5")
MUTED     = ("#64748B", "#8B98AD")
TEXT2     = MUTED

ACCENT          = ("#2563EB", "#60A5FA")
ACCENT_FILL     = ("#2563EB", "#2563EB")
ACCENT_FILL_HOV = ("#1D4ED8", "#1D4ED8")
ACCENT_SOFT     = ("#E3ECFF", "#172A52")
GREEN           = ("#059669", "#34D399")
GREEN_FILL      = ("#059669", "#059669")
GREEN_FILL_HOV  = ("#047857", "#047857")
GREEN_SOFT      = ("#D9F7E8", "#0F2F25")
RED             = ("#DC2626", "#F87171")
RED_FILL        = ("#DC2626", "#DC2626")
RED_FILL_HOV    = ("#B91C1C", "#B91C1C")
RED_SOFT        = ("#FDE8E8", "#3A1A1F")
YELLOW          = ("#B45309", "#FBBF24")
YELLOW_SOFT     = ("#FEF3C7", "#3A2E10")
PURPLE          = ("#7C3AED", "#A78BFA")
BRAND_BG        = ("#1E3A8A", "#0F1D45")
DARK_ACC        = ACCENT_SOFT
TOAST_BG        = PANEL

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")

FONT_FAMILY = "Segoe UI"
MONO_FAMILY = "Consolas"

def F(size=13, weight="normal"):
    return (FONT_FAMILY, size, weight)


# ══════════════════════════════════════════════════════════════════════════════
# UI ICONS  (Pillow-drawn — theme-aware, crisp on HiDPI, no emoji dependency)
# ══════════════════════════════════════════════════════════════════════════════
_ICON_PX_CACHE  = {}
_ICON_IMG_CACHE = {}


def _hex_to_rgba(h, a=255):
    h = h.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), a)


def _draw_icon(name, color_hex, px):
    key = (name, color_hex, px)
    if key in _ICON_PX_CACHE:
        return _ICON_PX_CACHE[key]
    S = 8
    N = 24 * S
    img = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    col = _hex_to_rgba(color_hex)
    W = 1.9
    k = S

    def P(p):   return (p[0] * k, p[1] * k)
    def dot(p, r): d.ellipse([p[0]*k-r*k, p[1]*k-r*k, p[0]*k+r*k, p[1]*k+r*k], fill=col)

    def ln(*pts, width=W):
        wpx = int(width * k)
        pts = [P(p) for p in pts]
        d.line(pts, fill=col, width=wpx, joint="curve")
        for p in pts:
            d.ellipse([p[0]-wpx/2, p[1]-wpx/2, p[0]+wpx/2, p[1]+wpx/2], fill=col)

    def rrect(x0, y0, x1, y1, r=2.5, fill=False, width=W):
        box = [x0*k, y0*k, x1*k, y1*k]
        if fill: d.rounded_rectangle(box, radius=r*k, fill=col)
        else:    d.rounded_rectangle(box, radius=r*k, outline=col, width=int(width*k))

    def circ(cx, cy, r, fill=False, width=W):
        box = [(cx-r)*k, (cy-r)*k, (cx+r)*k, (cy+r)*k]
        if fill: d.ellipse(box, fill=col)
        else:    d.ellipse(box, outline=col, width=int(width*k))

    def arc(cx, cy, r, a0, a1, width=W):
        box = [(cx-r)*k, (cy-r)*k, (cx+r)*k, (cy+r)*k]
        d.arc(box, a0, a1, fill=col, width=int(width*k))
        for a in (a0, a1):
            x = cx + r * _math.cos(_math.radians(a))
            y = cy + r * _math.sin(_math.radians(a))
            dot((x, y), width/2)

    def poly(pts, fill=True, width=W):
        pts = [P(p) for p in pts]
        if fill: d.polygon(pts, fill=col)
        else:    ln(*[(x/k, y/k) for x, y in pts+[pts[0]]], width=width)

    n = name
    if n == "usb":
        ln((12,19),(12,5)); poly([(9.3,6.3),(12,2.5),(14.7,6.3)])
        ln((12,15),(7,12),(7,9.5)); rrect(5.3,6.4,8.7,9.6,r=0.4,fill=True)
        ln((12,12.5),(17,10),(17,8.6)); circ(17,7.4,1.7,fill=True); circ(12,19.6,2.3,fill=True)
    elif n == "server":
        rrect(3.5,3.5,20.5,10.5,r=2.2); rrect(3.5,13.5,20.5,20.5,r=2.2)
        circ(7.5,7,1.0,fill=True); circ(7.5,17,1.0,fill=True)
        ln((12,7),(17,7),width=1.6); ln((12,17),(17,17),width=1.6)
    elif n == "monitor":
        rrect(3,4,21,16,r=2.2); ln((12,16),(12,20)); ln((8,20),(16,20))
    elif n == "gear":
        circ(12,12,5.2); circ(12,12,1.8,fill=True)
        for i in range(8):
            a = _math.radians(i*45)
            ln((12+7.3*_math.cos(a),12+7.3*_math.sin(a)),
               (12+9.4*_math.cos(a),12+9.4*_math.sin(a)), width=2.4)
    elif n == "info":
        circ(12,12,9); circ(12,7.6,1.1,fill=True); ln((12,11),(12,16.8))
    elif n == "refresh":
        arc(12,12,7.5,40,330); poly([(17.2,3.8),(18.4,9.6),(12.4,8.2)])
    elif n == "send":
        poly([(3,11),(21,3),(14,21),(11,13)], fill=False); ln((21,3),(11,13))
    elif n == "arrow_left":
        ln((20,12),(5,12)); ln((11,6),(5,12),(11,18))
    elif n == "check":
        ln((5,12.5),(10,17.5),(19,7), width=2.4)
    elif n == "x":
        ln((6,6),(18,18),width=2.2); ln((18,6),(6,18),width=2.2)
    elif n == "warning":
        poly([(12,3.5),(21.5,20),(2.5,20)], fill=False)
        ln((12,9.5),(12,14.5)); circ(12,17.4,0.9,fill=True)
    elif n == "globe":
        circ(12,12,9); d.ellipse([8*k,3*k,16*k,21*k], outline=col, width=int(1.6*k))
        ln((3,12),(21,12),width=1.6)
    elif n == "logout":
        ln((10,4),(5,4),(5,20),(10,20)); ln((9,12),(20,12)); ln((16,8),(20,12),(16,16))
    elif n == "sun":
        circ(12,12,4.2)
        for i in range(8):
            a = _math.radians(i*45)
            ln((12+7*_math.cos(a),12+7*_math.sin(a)),
               (12+9.4*_math.cos(a),12+9.4*_math.sin(a)), width=1.9)
    elif n == "moon":
        m = Image.new("L",(N,N),0); md = ImageDraw.Draw(m)
        md.ellipse([4*k,3*k,20*k,19*k+2*k],fill=255); md.ellipse([9*k,0*k,25*k,14*k],fill=0)
        solid = Image.new("RGBA",(N,N),col); img.paste(solid,(0,0),m); d = ImageDraw.Draw(img)
    elif n == "minus":  ln((6,12),(18,12),width=2.2)
    elif n == "copy":
        ln((15,9),(15,4),(4,4),(4,15),(9,15)); rrect(9,9,20,20,r=2.2)
    elif n == "trash":
        ln((4,7),(20,7)); ln((9,7),(9,4.5),(15,4.5),(15,7))
        d.rounded_rectangle([6*k,7*k,18*k,20*k],radius=2*k,outline=col,width=int(W*k))
        ln((10,11),(10,16),width=1.6); ln((14,11),(14,16),width=1.6)
    elif n == "eye":
        d.ellipse([2.5*k,6.5*k,21.5*k,17.5*k],outline=col,width=int(W*k)); circ(12,12,2.6,fill=True)
    elif n == "eye_off":
        d.ellipse([2.5*k,6.5*k,21.5*k,17.5*k],outline=col,width=int(W*k))
        circ(12,12,2.6,fill=True); ln((4,20),(20,4),width=2.2)
    elif n == "mail":
        rrect(3,5.5,21,18.5,r=2.4); ln((3.8,7),(12,13.2),(20.2,7))
    elif n == "lock":
        rrect(5.5,11,18.5,20.5,r=2.4); arc(12,11,4,180,360); circ(12,15.5,1.2,fill=True)
    elif n == "camera":
        rrect(3,7.5,21,19.5,r=2.6); ln((8,7.5),(9.5,4.5),(14.5,4.5),(16,7.5),width=1.7)
        circ(12,13.5,3.4)
    elif n == "printer":
        rrect(3,9,21,18,r=2.4); rrect(7,3.5,17,9,r=1.2); rrect(7,14,17,20.5,r=1.2)
    elif n == "mouse":
        rrect(6.5,3,17.5,21,r=5.5); ln((12,3.5),(12,10))
    elif n == "keyboard":
        rrect(2,6,22,18,r=2.6)
        for x in (6,10,14,18): circ(x,10,0.8,fill=True)
        ln((7,14.2),(17,14.2),width=1.6)
    elif n == "headset":
        arc(12,12.5,8,180,360); rrect(3.5,12,7.2,18.5,r=1.6); rrect(16.8,12,20.5,18.5,r=1.6)
    elif n == "wireless":
        arc(12,18,4,225,315); arc(12,18,8,225,315); arc(12,18,12,225,315)
        circ(12,18,1.3,fill=True)
    elif n == "hub":
        circ(12,12,2.4,fill=True)
        for (x,y) in ((5,5.5),(19,5.5),(12,20)):
            ln((12,12),(x,y),width=1.6); circ(x,y,2.0)
    elif n == "drive":
        rrect(3,8.5,21,17.5,r=2.6); circ(17,13,1.1,fill=True); ln((6.5,13),(11,13),width=1.6)
    elif n == "key":
        circ(7.8,12,3.8); ln((11.6,12),(21,12)); ln((17,12),(17,15.5)); ln((20.5,12),(20.5,14.5))
    elif n == "fingerprint":
        arc(12,13,3,200,340); arc(12,13,6,190,350); arc(12,13,9,195,345)
        ln((12,13),(12,18.5)); ln((8.2,15),(8.2,19)); ln((15.8,14),(15.8,17.5))
    elif n == "card":
        rrect(2,5,22,19,r=2.6); ln((2.5,10),(21.5,10),width=2.6); ln((6,15),(11,15),width=1.6)
    elif n == "plug":
        ln((9,3),(9,8)); ln((15,3),(15,8)); rrect(6,8,18,14,r=2); ln((12,14),(12,21))
    elif n == "chevron_down": ln((6,9),(12,15),(18,9),width=2.2)
    elif n == "chevron_up":   ln((6,15),(12,9),(18,15),width=2.2)
    elif n == "more":
        for x in (5.5,12,18.5): circ(x,12,1.9,fill=True)
    else:
        circ(12,12,8)

    out = img.resize((px, px), Image.LANCZOS)
    _ICON_PX_CACHE[key] = out
    return out


def ui_icon(name, size=18, color=None):
    color = color or TEXT
    if isinstance(color, str):
        color = (color, color)
    key = (name, size, tuple(color))
    img = _ICON_IMG_CACHE.get(key)
    if img is None:
        px  = size * 2
        img = ctk.CTkImage(light_image=_draw_icon(name, color[0], px),
                           dark_image =_draw_icon(name, color[1], px),
                           size=(size, size))
        _ICON_IMG_CACHE[key] = img
    return img


_DEVICE_ICON_KEYWORDS = [
    ("camera","camera"),("webcam","camera"),("printer","printer"),("scanner","printer"),
    ("mouse","mouse"),("2.4g","mouse"),("receiver","mouse"),("keyboard","keyboard"),
    ("audio","headset"),("headset","headset"),("headphone","headset"),("microphone","headset"),
    ("bluetooth","wireless"),("wireless","wireless"),("wifi","wireless"),("modem","wireless"),("hub","hub"),
    ("disk","drive"),("storage","drive"),("pendrive","drive"),("flash","drive"),("drive","drive"),
    ("fingerprint","fingerprint"),("biometric","fingerprint"),("mantra","fingerprint"),
    ("mfs","fingerprint"),("morpho","fingerprint"),("secugen","fingerprint"),("startek","fingerprint"),
    ("dongle","key"),("token","key"),("key","key"),("smart","card"),("card","card"),
]


def device_icon_name(device_name):
    low = (device_name or "").lower()
    for kw, icon in _DEVICE_ICON_KEYWORDS:
        if kw in low:
            return icon
    return "usb"


def logo_image(px=64):
    S = 4; N = px * S
    tile = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    ImageDraw.Draw(tile).rounded_rectangle([0, 0, N-1, N-1], radius=int(N*0.26),
                                           fill=_hex_to_rgba("#2563EB"))
    glyph = _draw_icon("usb", "#FFFFFF", int(N*0.62))
    off = (N - glyph.width) // 2
    tile.alpha_composite(glyph, (off, off))
    return tile.resize((px, px), Image.LANCZOS)


# ══════════════════════════════════════════════════════════════════════════════
# UI COMPONENT LIBRARY
# ══════════════════════════════════════════════════════════════════════════════
_BTN_STYLES = {
    "primary":      dict(fg_color=ACCENT_FILL, hover_color=ACCENT_FILL_HOV, text_color="white", border_width=0),
    "success":      dict(fg_color=GREEN_FILL,  hover_color=GREEN_FILL_HOV,  text_color="white", border_width=0),
    "danger_solid": dict(fg_color=RED_FILL,    hover_color=RED_FILL_HOV,    text_color="white", border_width=0),
    "secondary":    dict(fg_color="transparent", hover_color=HOVER,      text_color=TEXT,   border_width=1, border_color=BORDER),
    "danger":       dict(fg_color="transparent", hover_color=RED_SOFT,   text_color=RED,    border_width=1, border_color=RED),
    "warn":         dict(fg_color="transparent", hover_color=YELLOW_SOFT,text_color=YELLOW, border_width=1, border_color=YELLOW),
    "ghost":        dict(fg_color="transparent", hover_color=HOVER,      text_color=MUTED,  border_width=0),
}

_BADGE_STYLES = {
    "success": (GREEN_SOFT,  GREEN),
    "danger":  (RED_SOFT,   RED),
    "warning": (YELLOW_SOFT,YELLOW),
    "info":    (ACCENT_SOFT,ACCENT),
    "neutral": (PANEL_ALT,  MUTED),
}


def ui_button(parent, text, kind="secondary", command=None, icon=None,
              width=None, height=36, **kw):
    style = dict(_BTN_STYLES[kind])
    style.update(kw)
    args = dict(text=text, height=height, corner_radius=9, font=F(12, "bold"),
                command=command, text_color_disabled=MUTED, **style)
    if width:   args["width"] = width
    if icon:
        tint = style["text_color"]
        if tint == "white": tint = ("#FFFFFF", "#FFFFFF")
        args["image"] = ui_icon(icon, 16, tint)
        args["compound"] = "left"
    return ctk.CTkButton(parent, **args)


def ui_badge(parent, text, kind="neutral"):
    bg, fg = _BADGE_STYLES[kind]
    return ctk.CTkLabel(parent, text=f"  {text}  ", fg_color=bg, text_color=fg,
                        corner_radius=8, height=24, font=F(11, "bold"))


def ui_set_badge(label, text, kind):
    bg, fg = _BADGE_STYLES[kind]
    label.configure(text=f"  {text}  ", fg_color=bg, text_color=fg)


def ui_card(parent, **kw):
    args = dict(fg_color=PANEL, corner_radius=14, border_width=1, border_color=BORDER)
    args.update(kw)
    return ctk.CTkFrame(parent, **args)


def ui_label(parent, text, size=13, weight="normal", color=TEXT, **kw):
    args = dict(text=text, font=F(size, weight), text_color=color)
    args.update(kw)
    return ctk.CTkLabel(parent, **args)


def ui_icon_tile(parent, icon_name, size=44, icon_size=22, color=None, bg=None, radius=12):
    return ctk.CTkLabel(parent, text="", image=ui_icon(icon_name, icon_size, color or ACCENT),
                        width=size, height=size, corner_radius=radius, fg_color=bg or PANEL_ALT)


def ui_divider(parent, **kw):
    return ctk.CTkFrame(parent, height=1, fg_color=BORDER, corner_radius=0, **kw)


def ui_entry(parent, placeholder="", show=None, height=42, width=None):
    args = dict(placeholder_text=placeholder, height=height, corner_radius=10,
                fg_color=ENTRY_BG, border_color=BORDER, border_width=1,
                font=F(13), text_color=TEXT)
    if show:  args["show"]  = show
    if width: args["width"] = width
    return ctk.CTkEntry(parent, **args)


def ui_logo(px=40):
    img = logo_image(px * 2)
    return ctk.CTkImage(light_image=img, dark_image=img, size=(px, px))


def ui_scroll(parent, **kw):
    args = dict(fg_color="transparent", scrollbar_button_color=PANEL_ALT,
                scrollbar_button_hover_color=BORDER)
    args.update(kw)
    return ctk.CTkScrollableFrame(parent, **args)


def log_tag_for(msg):
    low = msg.lower()
    if "❌" in msg or "error" in low or "failed" in low: return "err"
    if "⚠" in msg or "warn" in low:                       return "warn"
    if "✅" in msg:                                        return "ok"
    return None


# ── Logging Handler ────────────────────────────────────────────────────────────
class TextBoxHandler(logging.Handler):
    def __init__(self, buffer_list):
        super().__init__()
        self._w = None
        self.buffer = buffer_list
        self._pending = collections.deque()
        self._lock = threading.Lock()

    @staticmethod
    def _prepare(w):
        try:
            w.tag_config("err",  foreground="#EF4444")
            w.tag_config("warn", foreground="#D97706")
            w.tag_config("ok",   foreground="#10B981")
        except Exception: pass

    @staticmethod
    def _insert(w, msg):
        tag = log_tag_for(msg)
        if tag: w.insert("end", msg + "\n", tag)
        else:   w.insert("end", msg + "\n")

    def set_widget(self, widget):
        with self._lock:
            self._w = widget
            snapshot = list(self.buffer)
            self._pending.clear()
        if widget:
            try:
                self._prepare(widget)
                widget.configure(state="normal")
                widget.delete("1.0", "end")
                for msg in snapshot: self._insert(widget, msg)
                widget.see("end")
                widget.configure(state="disabled")
            except Exception: pass

    def emit(self, record):
        try:    msg = self.format(record)
        except: return
        with self._lock:
            self.buffer.append(msg)
            if len(self.buffer) > 2000: del self.buffer[0]
            if self._w is not None: self._pending.append(msg)

    def flush_pending(self):
        with self._lock:
            msgs = list(self._pending)
            self._pending.clear()
            w = self._w
        if not msgs or w is None: return
        try:
            w.configure(state="normal")
            for m in msgs: self._insert(w, m)
            w.see("end")
            w.configure(state="disabled")
        except Exception: pass

    def clear(self):
        with self._lock:
            self.buffer.clear(); self._pending.clear(); w = self._w
        if w is not None:
            try:
                w.configure(state="normal"); w.delete("1.0", "end")
                w.configure(state="disabled")
            except Exception: pass


# ── Auto-start Helpers ─────────────────────────────────────────────────────────
def _exe_path():
    if getattr(sys, "frozen", False): return sys.executable
    return os.path.abspath(__file__)

def is_autostart_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_KEY, 0, winreg.KEY_READ) as k:
            winreg.QueryValueEx(k, REG_NAME); return True
    except Exception: return False

def enable_autostart():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_KEY, 0, winreg.KEY_WRITE) as k:
            winreg.SetValueEx(k, REG_NAME, 0, winreg.REG_SZ, f'"{_exe_path()}" --tray')
    except Exception as e: logging.warning(f"Autostart enable failed: {e}")

def disable_autostart():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_KEY, 0, winreg.KEY_WRITE) as k:
            winreg.DeleteValue(k, REG_NAME)
    except Exception: pass


# ══════════════════════════════════════════════════════════════════════════════
# MAIN APPLICATION
# ══════════════════════════════════════════════════════════════════════════════
class BhavyaApp(ctk.CTk):

    def __init__(self):
        super().__init__()
        self.withdraw()                         # stay hidden until sized + centred (no flash at a random spot)
        self.title(APP_NAME)
        self._icon_img = None
        self.after(300, self._apply_window_icon)  # CTk installs its own icon at ~200 ms; ours must come after
        self._init_geometry()
        self.configure(fg_color=BG)
        self.current_theme = "Dark"

        self.is_logged_in = False
        self.shared_email = ""

        # ── Server state ──────────────────────────────────────────────────────
        self.srv_auth       = ServerAuth()
        self.srv_db         = None
        self.usbip_srv      = UsbManager()
        self.bhavya_usb     = BhavyaUsbManager()
        self.srv_tunnel     = CloudflareTunnel()
        self.vh_engine      = VirtualHereEngine()
        cfg = load_srv_cfg()
        saved_eng = cfg.get("engine", "bhavyawire")
        self.srv_engine     = saved_eng if saved_eng in ("usbip", "bhavyawire", "virtualhere") else "bhavyawire"
        self.srv_usb        = self.bhavya_usb if self.srv_engine == "bhavyawire" else self.usbip_srv
        init_pc = cfg.get("computer_name") or socket.gethostname()
        self.srv_comp_name  = init_pc
        self.srv_comp_id    = _clean_id(init_pc)
        self.srv_tunnel_url = ""
        self.srv_local_ip   = _primary_ip()
        self.srv_history   = []
        self.srv_live_logs = []
        self._srv_sync_now = threading.Event()
        self._last_srv_devs_sig = None
        self._last_srv_clients_sig = None
        self._srv_log_handler = TextBoxHandler(self.srv_live_logs)
        self._srv_log_handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
        logging.getLogger("Server").addHandler(self._srv_log_handler)

        # ── Client state ──────────────────────────────────────────────────────
        self.cli_auth       = ClientAuth()
        self.cli_db         = None
        self.cli_usb        = UsbipClient()
        cli_cfg             = load_cli_cfg()
        self.cli_engine     = cli_cfg.get("engine", "bhavyawire")
        self.cli_auto_mount = cli_cfg.get("auto_mount", False)  # Default OFF — user must click Connect manually
        self.cli_running    = False
        self.cli_computers  = []
        self.cli_selected   = None
        self.cli_attached   = {}        # 'comp:bus' -> host the link was made through
        self._conn          = {}        # 'comp:bus' -> watchdog state (since / fails / next / state)
        self._user_released = {}        # 'comp:bus' -> time the user/server released it on purpose
        self._host_cache    = {}        # comp id -> (time, chosen host, (ip, tunnel))
        self._rc_base, self._rc_max_fails = 5, 6      # reconnect back-off base (s) / attempts before giving up
        self._conn_grace, self._srv_free_polls, self._probe_every = 30, 3, 8
        self._tray_hint_shown = False
        self._srv_inuse = 0
        self._restore_skip = False
        self.cli_poll_event = threading.Event()
        self.cli_heartbeats = {}
        # ✅ FIX: unique client id matching srv_comp_id
        self._my_client_id  = self.srv_comp_id
        self.cli_dev_cache  = {}
        self.cli_history    = []
        self.cli_live_logs  = []
        self.cli_local_devices = []
        self._cli_log_handler = TextBoxHandler(self.cli_live_logs)
        self._cli_log_handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
        logging.getLogger("Client").addHandler(self._cli_log_handler)

        # ── Session generation counter ─────────────────────────────────────────
        self._gen = 0

        # ✅ FIX: lock prevents sync_usb() from racing push-command Firebase writes
        self._usb_sync_lock = threading.Lock()

        self._network_ok     = True
        self._reconnect_lock = threading.Lock()

        self._tray = None
        threading.Thread(target=self._run_tray, daemon=True).start()

        self.main_container = ctk.CTkFrame(self, fg_color="transparent")
        self.main_container.pack(fill="both", expand=True)
        self._toast_frame = None

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<Unmap>", self._on_unmap)
        self.after(250, self._drain_logs)
        self._startup_screen()

    # ── Sign-in persistence / startup ─────────────────────────────────────────
    def _startup_screen(self):
        sess = load_session()
        if sess: self._restore_session(sess)
        else:    self._show_login_screen()

    def _show_restoring_screen(self, email):
        self._clear_main()
        box = ctk.CTkFrame(self.main_container, fg_color="transparent")
        box.place(relx=0.5, rely=0.5, anchor="center")
        ctk.CTkLabel(box, text="", image=ui_logo(64)).pack()
        ui_label(box, "Signing you in…", 20, "bold").pack(pady=(18, 4))
        ui_label(box, email, 12, color=MUTED).pack()
        self._restore_status = ui_label(box, "Please wait", 12, color=MUTED)
        self._restore_status.pack(pady=(14, 8))
        bar = ctk.CTkProgressBar(box, width=240, height=4, mode="indeterminate",
                                 progress_color=ACCENT_FILL, fg_color=BORDER)
        bar.pack(); bar.start()
        ui_button(box, "Use a different account", "ghost", command=self._restore_cancel,
                  height=32).pack(pady=(18, 0))

    def _ui(self, fn):
        """Run `fn` on the Tk thread from a worker thread. If the main loop has not started yet
        (the sign-in restore begins during __init__) Tk raises RuntimeError - wait and retry."""
        for _ in range(300):
            try:
                self.after(0, fn); return
            except RuntimeError:
                time.sleep(0.1)

    def _restore_cancel(self):
        self._restore_skip = True
        clear_session()
        self._show_login_screen()

    def _set_restore_status(self, text):
        try:
            if self._restore_status.winfo_exists(): self._restore_status.configure(text=text)
        except Exception: pass

    def _restore_session(self, sess):
        """Sign in again from the saved refresh token (no password needed). Retries while offline."""
        email = sess["email"]
        self._restore_skip = False
        self._show_restoring_screen(email)

        def _run():
            delay = 2.0
            while not self._restore_skip:
                state = self.srv_auth.restore(sess["refresh_token"])
                if self._restore_skip:
                    self.srv_auth.stop(); return
                if state == "ok":
                    break
                if state == "invalid":                       # revoked / account removed -> real sign-in needed
                    clear_session()
                    self._ui(lambda: self._show_login_screen("Your session has expired. Please sign in again."))
                    return
                self._ui(lambda: self._set_restore_status("Waiting for the internet connection…"))
                for _ in range(int(delay * 10)):             # small steps so "Use a different account" reacts at once
                    if self._restore_skip: return
                    time.sleep(0.1)
                delay = min(delay * 1.5, 15)
            else:
                return
            self.cli_auth.adopt(self.srv_auth)
            try:
                url = f"{RTDB_URL}/users/{self.srv_auth.uid}/disabled.json?auth={self.srv_auth.id_token}"
                r = requests.get(url, timeout=8)
                if r.status_code == 200 and r.json() is True:
                    self.srv_auth.stop(); self.cli_auth.stop(); clear_session()
                    self._ui(lambda: self._show_login_screen("Your account has been disabled by the administrator."))
                    return
            except Exception: pass
            pc = sess.get("computer_name") or load_srv_cfg().get("computer_name") or socket.gethostname()
            self.shared_email = email
            self.srv_comp_name = pc
            self.srv_comp_id = _clean_id(pc)
            self._my_client_id = self.srv_comp_id
            self._on_signed_in(email, pc)
            self.is_logged_in = True
            self._init_background_services()
            self._ui(self._show_dashboard)

        threading.Thread(target=_run, daemon=True).start()

    def _on_signed_in(self, email, pc):
        """After ANY successful sign-in: remember the session and keep it current."""
        def _persist(tok=None):
            save_session(email, pc, self.srv_auth.uid, tok or self.srv_auth.refresh_token)
        self.srv_auth.persist_cb = self.cli_auth.persist_cb = _persist
        self.srv_auth.lost_cb = self.cli_auth.lost_cb = lambda: self.after(0, self._session_expired)
        _persist()

    def _session_expired(self):
        if not self.is_logged_in: return
        self._stop_services(); clear_session(); self.is_logged_in = False
        try: self.deiconify(); self.lift()
        except Exception: pass
        self._show_login_screen("Your session has expired. Please sign in again.")

    # ── Window close / exit ───────────────────────────────────────────────────
    def _on_close(self):
        """The window's X hides the app to the tray instead of quitting, so connections stay up."""
        if self._tray is None:
            self._request_exit(); return
        self.hide_to_tray()
        if not self._tray_hint_shown:
            self._tray_hint_shown = True
            try:
                self._tray.notify("BhavyaUSBIP is still running in the tray, so your devices stay connected. "
                                  "Right-click the tray icon and choose Exit to quit.", APP_NAME)
            except Exception: pass

    def _request_exit(self, *_):
        """Exit (tray menu runs this on its own thread). Warns first if devices would be disconnected."""
        if threading.current_thread() is not threading.main_thread():
            self.after(0, self._request_exit); return
        n_cli = len(self.cli_attached); n_srv = int(getattr(self, "_srv_inuse", 0))
        if n_cli or n_srv:
            try: self.deiconify(); self.lift()
            except Exception: pass
            parts = []
            if n_cli: parts.append(f"{n_cli} device{'s' if n_cli != 1 else ''} connected to this PC")
            if n_srv: parts.append(f"{n_srv} device{'s' if n_srv != 1 else ''} in use by clients")
            self._confirm("Quit BhavyaUSBIP?", (" and ".join(parts)).capitalize() + " will be disconnected.",
                          "Quit", self._exit_app)
        else:
            self._exit_app()

    # ── Connection stability ──────────────────────────────────────────────────
    @staticmethod
    def _lan_port_open(ip, port=3240, timeout=0.8):
        if not ip or ip.startswith(("127.", "169.254.", "0.")): return False
        try:
            with socket.create_connection((ip, port), timeout=timeout): return True
        except OSError: return False

    def _pick_host(self, comp):
        """Prefer a direct LAN connection (fast + stable) when the server port is reachable;
        otherwise use the internet tunnel."""
        cid = comp.get("_id", ""); ip = comp.get("local_ip", "") or ""; tun = comp.get("tunnel_address", "") or ""
        engine = comp.get("engine", "usbip")
        chk_port = (BHAVYAWIRE_PORT if engine in ("bhavyawire", "android_relay")
                    else (7575 if engine == "virtualhere" else 3240))
        relay_pc = comp.get("relay_pc_id", "") or ""
        sig = (ip, tun, engine, relay_pc); now = time.time()
        c = self._host_cache.get(cid)
        if c and c[2] == sig and now - c[0] < 60: return c[1]
        if engine == "android_relay" and relay_pc and relay_pc == getattr(self, "srv_comp_id", "") and self.srv_running:
            host = "127.0.0.1"
        else:
            host = ip if self._lan_port_open(ip, port=chk_port) else (tun or ip)
        self._host_cache[cid] = (now, host, sig)
        return host

    def _attach_for_comp(self, host, bus_id, comp):
        comp = comp or {}
        return self.cli_usb.attach(
            host, bus_id,
            engine=comp.get("engine", "usbip"),
            relay_peer_id=comp.get("relay_peer_id", "") or "",
            relay_token=comp.get("relay_token", "") or "",
            relay_port=comp.get("relay_port", BHAVYAWIRE_PORT) or BHAVYAWIRE_PORT,
        )

    def _hist_cli(self, text):
        entry = f"[{time.strftime('%H:%M:%S')}] {text}"
        self.cli_history.append(entry)
        if hasattr(self, '_cli_hist_box') and self._cli_hist_box.winfo_exists():
            self._append_box(self._cli_hist_box, entry)

    def _watch_connection(self, comp, comp_id, host, dev, cli_usb, cli_db, clog, alive):
        """Keep established connections alive. If the link dropped (tunnel restart, network blip, PC sleep,
        app restart) re-attach automatically with back-off; give up after a few tries."""
        bus_id = dev.get("bus_id", ""); akey = f"{comp_id}:{bus_id}"
        if not bus_id: return
        if dev.get("command") in ("connect", "disconnect") or dev.get("command_status") == "pending":
            return                                                    # a command is in flight
        now = time.time()
        rel = self._user_released.get(akey)
        if rel and now - rel < 120: return                            # released on purpose
        my_id = self._my_client_id; holder = dev.get("attached_client_id", ""); status = dev.get("status", "")
        held_local = akey in self.cli_attached
        if not held_local and holder != my_id:
            self._conn.pop(akey, None); return                        # nothing of ours here
        st = self._conn.setdefault(akey, {})
        host_used = self.cli_attached.get(akey) if held_local else host
        if not isinstance(host_used, str): host_used = host

        lost = False
        if not held_local:                                            # DB says it is ours, nothing attached locally
            lost = True
        else:
            st.setdefault("since", now)
            if now >= st.get("probe_at", 0):
                st["probe_at"] = now + self._probe_every
                if cli_usb.check(host_used, bus_id) is False: lost = True
            # server-side signal: usbipd reports it NOT attached although we think we hold it
            if holder == my_id and status in ("shared", "available") and now - st["since"] > self._conn_grace:
                st["free_n"] = st.get("free_n", 0) + 1
            else:
                st["free_n"] = 0
            if st["free_n"] >= self._srv_free_polls: lost = True
            if not lost and holder == "" and status == "in_use" and now >= st.get("repair_at", 0):
                st["repair_at"] = now + 60                            # doc was re-created: re-assert ownership
                cli_db.update(f"computers/{comp_id}/usb_devices", dev.get("_id"), {"attached_client_id": my_id})
        if not lost:
            if st.get("state") == "reconnecting": st["state"] = "ok"
            return
        if now < st.get("next", 0) or not alive(): return
        self._reconnect(comp, comp_id, dev, akey, host_used, st, cli_usb, cli_db, clog, alive)

    def _reconnect(self, comp, comp_id, dev, akey, host_used, st, cli_usb, cli_db, clog, alive):
        bus_id = dev.get("bus_id", ""); name = dev.get("name", "Device"); my_id = self._my_client_id
        n = st.get("fails", 0)
        st["state"] = "reconnecting"
        if n == 0:
            clog.warning(f"🔄 Connection lost: {name} - reconnecting…")
            self._hist_cli(f"Connection lost: {name} - reconnecting…")
            self.after(0, lambda: self.show_toast(f"Connection lost: {name}. Reconnecting…", "warning", 4000))
        self.after(0, self._refresh_devices_ui)
        self.cli_attached.pop(akey, None)
        cli_usb.detach(bus_id, host_used)                            # clear the dead tunnel / stale port
        self._host_cache.pop(comp_id, None)                          # re-check LAN vs tunnel
        host = self._pick_host(comp)
        ok = alive() and self._attach_for_comp(host, bus_id, comp)
        if ok:
            self.cli_attached[akey] = host
            st.clear(); st.update(state="ok", fails=0, since=time.time(), probe_at=0)
            clog.info(f"✅ Reconnected: {name}")
            self._hist_cli(f"Reconnected: {name}")
            self.after(0, lambda: self.show_toast(f"Reconnected: {name}", "success"))
            if dev.get("attached_client_id", "") != my_id:
                cli_db.update(f"computers/{comp_id}/usb_devices", dev.get("_id"), {"attached_client_id": my_id})
        else:
            n += 1; st["fails"] = n
            st["next"] = time.time() + min(self._rc_base * (2 ** (n - 1)), 60)
            if n >= self._rc_max_fails:                              # give up cleanly
                self._conn.pop(akey, None); self._user_released[akey] = time.time()
                cli_db.update(f"computers/{comp_id}/usb_devices", dev.get("_id"), {"attached_client_id": ""})
                clog.error(f"❌ Could not reconnect {name}. Press Connect to try again.")
                self._hist_cli(f"Could not reconnect: {name}")
                self.after(0, lambda: self.show_toast(f"Connection lost: {name}. Press Connect to try again.", "error", 6000))
            self.after(0, self._refresh_devices_ui)

    def _drain_logs(self):
        try:
            self._srv_log_handler.flush_pending()
            self._cli_log_handler.flush_pending()
        except Exception: pass
        try: self.after(250, self._drain_logs)
        except Exception: pass

    # ── Window geometry helpers ───────────────────────────────────────────────
    def _scaling(self):
        try: return float(self._get_window_scaling())
        except Exception: return 1.0

    def _work_area(self):
        """Usable desktop rectangle in pixels (screen minus the taskbar)."""
        try:
            import ctypes
            from ctypes import wintypes
            r = wintypes.RECT()
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0):   # SPI_GETWORKAREA
                return r.left, r.top, r.right, r.bottom
        except Exception: pass
        return 0, 0, self.winfo_screenwidth(), self.winfo_screenheight()

    def _init_geometry(self):
        s = self._scaling(); l, t, r, b = self._work_area()
        # sizes are LOGICAL pixels; the work area is physical -> divide by the DPI scale
        self._win_w = int(max(640, min(1100, (r - l) / s - 40)))
        self._win_h = int(max(480, min(760, (b - t) / s - 40)))
        self.minsize(min(900, self._win_w), min(600, self._win_h))
        self._center_window()

    def _center_window(self):
        """Centre the main window in the usable screen area (works at any DPI scale)."""
        try:
            s = self._scaling(); l, t, r, b = self._work_area()
            w, h = self._win_w, self._win_h
            deco = int(32 * s)                                   # title-bar height
            x = l + max(((r - l) - int(w * s)) // 2, 0)
            y = t + max(((b - t) - int(h * s) - deco) // 2, 0)
            self.geometry(f"{w}x{h}+{x}+{y}")
        except Exception: pass

    def _place_dialog(self, dlg, W, H):
        """Centre a dialog over the main window (DPI aware)."""
        try:
            self.update_idletasks()
            try: s = float(dlg._get_window_scaling())
            except Exception: s = self._scaling()
            x = self.winfo_x() + (self.winfo_width()  - int(W * s)) // 2
            y = self.winfo_y() + (self.winfo_height() - int(H * s)) // 2
            dlg.geometry(f"{W}x{H}+{max(x, 0)}+{max(y, 0)}")
        except Exception: pass

    def _apply_window_icon(self):
        try:
            from PIL import ImageTk
            self._icon_img = ImageTk.PhotoImage(logo_image(64))  # keep a reference or Tk drops the image
            self.wm_iconphoto(True, self._icon_img)
        except Exception: pass

    def _on_unmap(self, event):
        if self.state() == 'iconic':
            self.hide_to_tray()

    # ══════════════════════════════════════════════════════════════════════════
    # TOAST
    # ══════════════════════════════════════════════════════════════════════════
    def show_toast(self, message: str, kind: str = "info", duration_ms: int = 3500):
        styles = {"success": ("check","info","success"),
                  "error":   ("x","danger","danger"),
                  "warning": ("warning","warning","warning"),
                  "info":    ("info","info","info")}
        icon, _, badge_kind = styles.get(kind, styles["info"])
        soft, strong = _BADGE_STYLES.get(badge_kind, _BADGE_STYLES["info"])
        if self._toast_frame and self._toast_frame.winfo_exists():
            try: self._toast_frame.destroy()
            except Exception: pass
        toast = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=12,
                             border_width=1, border_color=BORDER)
        self._toast_frame = toast
        toast.place(relx=1.0, rely=1.0, x=-24, y=-24, anchor="se")
        row = ctk.CTkFrame(toast, fg_color="transparent")
        row.pack(padx=12, pady=10)
        ctk.CTkLabel(row, text="", image=ui_icon(icon, 16, strong),
                     width=32, height=32, corner_radius=16, fg_color=soft).pack(side="left")
        ui_label(row, message, 13, wraplength=320, justify="left", anchor="w").pack(
            side="left", padx=(12, 4))
        toast.lift()
        self.after(duration_ms, lambda: toast.destroy() if toast.winfo_exists() else None)

    # ══════════════════════════════════════════════════════════════════════════
    # TRAY
    # ══════════════════════════════════════════════════════════════════════════
    def _make_tray_image(self): return logo_image(64)

    def _run_tray(self):
        try:
            menu = pystray.Menu(
                pystray.MenuItem(f"{APP_NAME} v{VERSION}", None, enabled=False),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Show Window", self._show_from_tray, default=True),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Exit", self._request_exit))
            self._tray = pystray.Icon(APP_NAME, self._make_tray_image(), APP_NAME, menu)
            self._tray.run()
        except Exception as e: logging.warning(f"Tray error: {e}")

    def _show_from_tray(self, *_):
        def _restore():
            try:
                self.deiconify()
                self.state("normal")
                self.lift()
                self.attributes("-topmost", True)
                self.attributes("-topmost", False)
                self.focus_force()
            except Exception:
                pass
        self.after(0, _restore)

    def hide_to_tray(self): self.withdraw()

    def _exit_app(self, *_):
        if threading.current_thread() is not threading.main_thread():
            self.after(0, self._exit_app); return        # tray menu calls us from its own thread
        try: self.withdraw()                              # vanish at once; cleanup may take a few seconds
        except Exception: pass
        self._stop_services(wait=True)
        if self._tray:
            try: self._tray.stop()
            except Exception: pass
        self.destroy()

    def _quit_app(self, *_):
        """Graceful quit used by the auto-updater before launching the new installer."""
        self._exit_app()

    # ══════════════════════════════════════════════════════════════════════════
    # SHARED UI HELPERS
    # ══════════════════════════════════════════════════════════════════════════
    def _toggle_theme(self):
        if self.current_theme == "Dark":
            ctk.set_appearance_mode("Light"); self.current_theme = "Light"
        else:
            ctk.set_appearance_mode("Dark");  self.current_theme = "Dark"
        try:
            self.theme_btn.configure(
                image=ui_icon("sun" if self.current_theme == "Dark" else "moon", 16, MUTED))
        except Exception: pass
        try: self._theme_var.set(self.current_theme == "Dark")
        except Exception: pass

    def _clear_main(self):
        if hasattr(self, 'main_container') and self.main_container and self.main_container.winfo_exists():
            self.main_container.destroy()
        self.main_container = ctk.CTkFrame(self, fg_color="transparent")
        self.main_container.pack(fill="both", expand=True)

    def _page_header(self, parent, title, subtitle="", badge=None, badge_attr=None):
        hdr = ctk.CTkFrame(parent, fg_color="transparent")
        hdr.pack(fill="x", padx=28, pady=(24, 16))
        left = ctk.CTkFrame(hdr, fg_color="transparent")
        left.pack(side="left", fill="x", expand=True)
        ui_label(left, title, 22, "bold", anchor="w").pack(anchor="w")
        if subtitle:
            ui_label(left, subtitle, 13, color=MUTED, anchor="w", justify="left",
                     wraplength=560).pack(anchor="w", pady=(2, 0))
        side = ctk.CTkFrame(hdr, fg_color="transparent", width=1, height=1)   # (an empty CTkFrame defaults to 200 px high)
        side.pack(side="right")
        if badge:
            b = ui_badge(side, badge[0], badge[1])
            b.pack(side="right")
            if badge_attr: setattr(self, badge_attr, b)
        return hdr, side

    def _empty_state(self, parent, icon, title, text=""):
        box = ctk.CTkFrame(parent, fg_color="transparent")
        box.pack(pady=44)
        ui_icon_tile(box, icon, size=64, icon_size=30, color=MUTED, radius=32).pack()
        ui_label(box, title, 15, "bold").pack(pady=(14, 4))
        if text: ui_label(box, text, 12, color=MUTED, justify="center", wraplength=380).pack()
        return box

    def _confirm(self, title, message, confirm_text, on_confirm, danger=True):
        dlg = ctk.CTkToplevel(self)
        dlg.title(title); dlg.resizable(False, False); dlg.configure(fg_color=PANEL)
        try: dlg.transient(self)
        except Exception: pass
        W, H = 440, 200
        self._place_dialog(dlg, W, H)
        body = ctk.CTkFrame(dlg, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=24, pady=(24, 8))
        ui_icon_tile(body, "warning" if danger else "info", size=42, icon_size=20,
                     color=RED if danger else ACCENT,
                     bg=RED_SOFT if danger else ACCENT_SOFT).pack(side="left", anchor="n")
        txt = ctk.CTkFrame(body, fg_color="transparent")
        txt.pack(side="left", fill="both", expand=True, padx=(16, 0))
        ui_label(txt, title, 15, "bold", anchor="w").pack(anchor="w")
        ui_label(txt, message, 12, color=MUTED, anchor="w", justify="left",
                 wraplength=300).pack(anchor="w", pady=(4, 0))
        btns = ctk.CTkFrame(dlg, fg_color="transparent")
        btns.pack(fill="x", padx=24, pady=(0, 20))
        def _ok(): dlg.destroy(); on_confirm()
        ui_button(btns, confirm_text, "danger_solid" if danger else "primary",
                  command=_ok, width=120).pack(side="right")
        ui_button(btns, "Cancel", "secondary", command=dlg.destroy, width=90).pack(
            side="right", padx=(0, 8))
        def _grab():
            try:
                if dlg.winfo_exists(): dlg.grab_set(); dlg.focus_force()
            except Exception: pass
        dlg.after(120, _grab)
        return dlg

    def _build_activity_panel(self, parent, side, height=140):
        handler = self._srv_log_handler if side == "srv" else self._cli_log_handler
        history = self.srv_history if side == "srv" else self.cli_history

        panel = ui_card(parent)
        panel.pack(side="bottom", fill="x", pady=(10, 0))
        head = ctk.CTkFrame(panel, fg_color="transparent")
        head.pack(fill="x", padx=14, pady=(8, 0))
        ui_label(head, "Activity", 13, "bold").pack(side="left")
        body = ctk.CTkFrame(panel, fg_color="transparent")
        body.pack(fill="x", padx=10, pady=(0, 10))
        tabs = ctk.CTkTabview(body, height=height, fg_color="transparent", corner_radius=8,
                              border_width=0, segmented_button_fg_color=PANEL_ALT,
                              segmented_button_selected_color=ACCENT_SOFT,
                              segmented_button_selected_hover_color=ACCENT_SOFT,
                              segmented_button_unselected_color=PANEL_ALT,
                              segmented_button_unselected_hover_color=HOVER, text_color=TEXT)
        tabs.pack(fill="x")
        tabs.add("Live logs"); tabs.add("History")

        def _box(tab):
            return ctk.CTkTextbox(tabs.tab(tab), state="disabled", wrap="word",
                                  font=(MONO_FAMILY, 11), fg_color="transparent",
                                  text_color=TEXT, corner_radius=0)
        log_box  = _box("Live logs");  log_box.pack(fill="both", expand=True)
        hist_box = _box("History");    hist_box.pack(fill="both", expand=True)
        state = {"open": True}

        def _toggle():
            if state["open"]: body.pack_forget(); toggle_btn.configure(image=ui_icon("chevron_up",16,MUTED))
            else:             body.pack(fill="x",padx=10,pady=(0,10)); toggle_btn.configure(image=ui_icon("chevron_down",16,MUTED))
            state["open"] = not state["open"]

        def _active(): return log_box if tabs.get() == "Live logs" else hist_box

        def _copy():
            try:
                self.clipboard_clear(); self.clipboard_append(_active().get("1.0","end").strip())
                self.show_toast("Copied to clipboard", "success", 1800)
            except Exception: pass

        def _clear():
            if tabs.get() == "Live logs": handler.clear()
            else:
                history.clear()
                try: hist_box.configure(state="normal"); hist_box.delete("1.0","end"); hist_box.configure(state="disabled")
                except Exception: pass

        toggle_btn = ui_button(head,"","ghost",command=_toggle,icon="chevron_down",width=32,height=28)
        toggle_btn.pack(side="right")
        ui_button(head,"","ghost",command=_clear,icon="trash",width=32,height=28).pack(side="right")
        ui_button(head,"","ghost",command=_copy,icon="copy",width=32,height=28).pack(side="right")

        for entry in history: self._append_box(hist_box, entry)
        handler.set_widget(log_box)
        if self.winfo_screenheight() < 800: _toggle()
        return log_box, hist_box

    def _build_device_card(self, parent, name, meta, icon, badge, badge_kind,
                           actions, more=(), border=None):
        """One USB device row. Fixed-width columns keep the badges and buttons aligned on every card."""
        card = ui_card(parent)
        if border: card.configure(border_color=border)
        card.pack(fill="x", padx=2, pady=6)
        row = ctk.CTkFrame(card, fg_color="transparent")
        row.pack(fill="x", padx=16, pady=14)
        row.grid_columnconfigure(1, weight=1)

        ui_icon_tile(row, icon).grid(row=0, column=0, sticky="w")
        info = ctk.CTkFrame(row, fg_color="transparent")
        info.grid(row=0, column=1, sticky="ew", padx=14)
        ui_label(info, name, 14, "bold", anchor="w").pack(anchor="w")
        ui_label(info, meta, 11, color=MUTED, anchor="w", font=(MONO_FAMILY, 11)).pack(anchor="w", pady=(2,0))

        bh = ctk.CTkFrame(row, fg_color="transparent", width=150, height=30)
        bh.grid(row=0, column=2, padx=(0,10))
        bh.pack_propagate(False)
        ui_badge(bh, badge, badge_kind).pack(expand=True)

        act = ctk.CTkFrame(row, fg_color="transparent")
        act.grid(row=0, column=3)
        for a in actions:
            b = ui_button(act, a["text"], a.get("kind","secondary"), command=a["cmd"],
                          icon=a.get("icon"), height=34, width=124)
            if a.get("disabled"): b.configure(state="disabled")
            b.pack(side="left")

        mw = ctk.CTkFrame(row, fg_color="transparent", width=40, height=34)
        mw.grid(row=0, column=4, padx=(6,0))
        mw.pack_propagate(False)
        if more:
            extra = ctk.CTkFrame(card, fg_color="transparent")
            state = {"open": False}
            def _toggle():
                if state["open"]: extra.pack_forget()
                else: extra.pack(fill="x", padx=16, pady=(0,14))
                state["open"] = not state["open"]
            ui_button(mw,"","ghost",command=_toggle,icon="more",width=34,height=34).pack()
            ui_divider(extra).pack(fill="x", pady=(0,12))
            for a in more:
                b = ui_button(extra, a["text"], a.get("kind","secondary"), command=a["cmd"],
                              icon=a.get("icon"), height=32)
                if a.get("disabled"): b.configure(state="disabled")
                b.pack(side="left", padx=(0,8))
        return card

    # ══════════════════════════════════════════════════════════════════════════
    # LOGIN SCREEN
    # ══════════════════════════════════════════════════════════════════════════
    def _show_login_screen(self, notice=""):
        self._clear_main()
        shell = ctk.CTkFrame(self.main_container, fg_color="transparent")
        shell.pack(fill="both", expand=True)

        soft = ("#C7D6F7", "#9FB3E3")
        brand = ctk.CTkFrame(shell, fg_color=BRAND_BG, corner_radius=0, width=420)
        brand.pack(side="left", fill="y")
        brand.pack_propagate(False)
        ui_label(brand, f"Version {VERSION}", 11, color=soft).pack(side="bottom", pady=20)
        inner = ctk.CTkFrame(brand, fg_color="transparent")
        inner.pack(expand=True, padx=48)
        ctk.CTkLabel(inner, text="", image=ui_logo(56)).pack(anchor="w")
        ui_label(inner, APP_NAME, 30, "bold", color="white", anchor="w").pack(anchor="w", pady=(18,6))
        ui_label(inner, "Share any USB device between PCs, over your network or the internet.",
                 14, color=soft, anchor="w", justify="left", wraplength=320).pack(anchor="w")
        feats = ctk.CTkFrame(inner, fg_color="transparent")
        feats.pack(anchor="w", pady=(30,0))
        for text in ("Secure cloud sign-in", "Works on LAN and over the internet",
                     "Printers, scanners, dongles and more"):
            r = ctk.CTkFrame(feats, fg_color="transparent")
            r.pack(anchor="w", pady=6)
            ctk.CTkLabel(r, text="", image=ui_icon("check", 14, ("#FFFFFF","#FFFFFF")),
                         width=26, height=26, corner_radius=13,
                         fg_color=("#2F4FA8","#1C3170")).pack(side="left")
            ui_label(r, text, 13, color=("#E3ECFF","#CBD9F6")).pack(side="left", padx=12)

        right = ctk.CTkFrame(shell, fg_color="transparent")
        right.pack(side="left", fill="both", expand=True)
        form = ctk.CTkFrame(right, fg_color="transparent")
        form.place(relx=0.5, rely=0.5, anchor="center")

        cfg = load_srv_cfg() or load_cli_cfg()
        ui_label(form, "Welcome back", 26, "bold", anchor="w").pack(anchor="w")
        ui_label(form, "Sign in, or create an account, to manage your USB devices.",
                 13, color=MUTED, anchor="w").pack(anchor="w", pady=(4,24))

        def _field(label, **kw):
            ui_label(form, label, 12, "bold", anchor="w").pack(anchor="w")
            e = ui_entry(form, width=380, **kw)
            e.pack(pady=(6,16))
            return e

        self._login_email = _field("Email address", placeholder="you@example.com")
        if cfg.get("email"): self._login_email.insert(0, cfg["email"])

        ui_label(form, "Password", 12, "bold", anchor="w").pack(anchor="w")
        pw_wrap = ctk.CTkFrame(form, fg_color="transparent")
        pw_wrap.pack(pady=(6,16))
        self._login_pass = ui_entry(pw_wrap, placeholder="Your password", show="•", width=380)
        self._login_pass.pack()
        pw_state = {"show": False}

        def _toggle_pw():
            pw_state["show"] = not pw_state["show"]
            self._login_pass.configure(show="" if pw_state["show"] else "•")
            eye_btn.configure(image=ui_icon("eye_off" if pw_state["show"] else "eye", 16, MUTED))

        eye_btn = ctk.CTkButton(pw_wrap, text="", image=ui_icon("eye",16,MUTED), width=32, height=32,
                                fg_color="transparent", hover_color=HOVER, corner_radius=8,
                                command=_toggle_pw)
        eye_btn.place(relx=1.0, x=-6, rely=0.5, anchor="e")

        self._login_pc = _field("Computer name", placeholder=socket.gethostname())
        self._login_pc.insert(0, cfg.get("computer_name", socket.gethostname()))
        self._login_pc.pack_configure(pady=(6,10))

        self._login_err = ui_label(form, "", 12, color=RED, anchor="w", justify="left", wraplength=380)
        if notice: self._login_err.configure(text=notice)
        self._login_err.pack(anchor="w", fill="x")

        self._login_btn = ui_button(form, "Sign In", "primary", command=self._do_unified_login, height=44)
        self._login_btn.configure(font=F(14, "bold"))
        self._login_btn.pack(fill="x", pady=(10,0))

        sep = ctk.CTkFrame(form, fg_color="transparent")
        sep.pack(fill="x", pady=14)
        ui_divider(sep).pack(side="left", fill="x", expand=True, pady=8)
        ui_label(sep, "  or  ", 11, color=MUTED).pack(side="left")
        ui_divider(sep).pack(side="left", fill="x", expand=True, pady=8)

        self._signup_btn = ui_button(form, "Create Account", "secondary",
                                     command=self._do_unified_signup, height=44)
        self._signup_btn.configure(font=F(14, "bold"))
        self._signup_btn.pack(fill="x")

        self._login_pass.bind("<Return>", lambda e: self._do_unified_login())
        self._login_email.bind("<Return>", lambda e: self._login_pass.focus())

    def _do_unified_login(self):    self._authenticate_user(is_signup=False)
    def _do_unified_signup(self):   self._authenticate_user(is_signup=True)

    def _authenticate_user(self, is_signup=False):
        email = self._login_email.get().strip()
        pw    = self._login_pass.get().strip()
        pc    = self._login_pc.get().strip() or socket.gethostname()

        if not email or not pw:
            self._login_err.configure(text="Email and password are required."); return
        if "@" not in email:
            self._login_err.configure(text="Please enter a valid email address."); return
        if len(pw) < 6:
            self._login_err.configure(text="Password must be at least 6 characters."); return

        self._login_btn.configure(state="disabled", text="Please wait…")
        self._signup_btn.configure(state="disabled")

        def _auth_thread():
            if is_signup:
                ok, err_msg = self.srv_auth.signup(email, pw)
                if ok: self.cli_auth.adopt(self.srv_auth)
                srv_ok = cli_ok = ok
            else:
                srv_ok = self.srv_auth.login(email, pw)
                cli_ok = self.cli_auth.login(email, pw)
                le = (self.srv_auth.last_error or self.cli_auth.last_error or "").upper()
                if not le or any(k in le for k in ("INVALID","EMAIL_NOT_FOUND","PASSWORD")):
                    err_msg = "Invalid email or password. Please try again."
                else:
                    err_msg = f"Could not sign in ({le.lower()}). Check your connection."
                if srv_ok and cli_ok:
                    try:
                        url = f"{RTDB_URL}/users/{self.srv_auth.uid}/disabled.json?auth={self.srv_auth.id_token}"
                        r   = requests.get(url, timeout=8)
                        if r.status_code == 200 and r.json() is True:
                            srv_ok = cli_ok = False
                            err_msg = "Your account has been disabled by the administrator."
                    except Exception: pass

            if srv_ok and cli_ok:
                save_srv_cfg({"email": email, "computer_name": pc})
                save_cli_cfg({"email": email})
                self.shared_email = email
                self.srv_comp_name = pc
                self.srv_comp_id = _clean_id(pc)
                self._my_client_id = self.srv_comp_id
                self._on_signed_in(email, pc)
                self.is_logged_in = True
                self._init_background_services()
                self.after(0, self._show_dashboard)
            else:
                self.srv_auth.stop(); self.cli_auth.stop()
                self.after(0, lambda: self._login_err.configure(text=err_msg))
                self.after(0, lambda: self._login_btn.configure(state="normal", text="Sign In"))
                self.after(0, lambda: self._signup_btn.configure(state="normal", text="Create Account"))

        threading.Thread(target=_auth_thread, daemon=True).start()

    def _init_background_services(self):
        self._gen += 1
        gen   = self._gen
        alive = lambda: gen == self._gen

        self.srv_db = ServerFirestore(self.srv_auth);  self.srv_running = True
        threading.Thread(target=self._server_loop, args=(gen,), daemon=True).start()

        self.cli_db = ClientFirestore(self.cli_auth);  self.cli_running = True
        cli_db = self.cli_db
        threading.Thread(target=self._client_poll_loop, args=(gen,), daemon=True).start()

        def _local_usb_poller():
            while alive():
                try: self.cli_local_devices = get_local_devices()
                except Exception: pass
                time.sleep(4)
        threading.Thread(target=_local_usb_poller, daemon=True).start()

        def _disabled_checker():
            while alive():
                time.sleep(15)
                if not alive(): break
                try:
                    url = f"{RTDB_URL}/users/{self.srv_auth.uid}/disabled.json?auth={self.srv_auth.id_token}"
                    r   = requests.get(url, timeout=8)
                    if r.status_code == 200 and r.json() is True and alive():
                        self.after(0, self._force_logout_disabled); break
                except Exception: pass
        threading.Thread(target=_disabled_checker, daemon=True).start()

        def _register_client_heartbeat():
            while alive():
                cli_db.update("clients", self._my_client_id, {
                    "name": self.srv_comp_name, "hostname": socket.gethostname(),
                    "online": True, "last_seen": int(time.time()),
                    "last_seen_ms": {".sv": "timestamp"}}, retries=1)
                for _ in range(30):
                    if not alive(): break
                    time.sleep(1)
            cli_db.update("clients", self._my_client_id,
                          {"online": False, "last_seen": int(time.time())}, retries=2)
        threading.Thread(target=_register_client_heartbeat, daemon=True).start()

        def _network_monitor():
            while alive():
                try:
                    # ✅ FIX: use port 53 (DNS) for 8.8.8.8, not 443 (HTTPS)
                    socket.create_connection(("8.8.8.8", 53), timeout=4).close()
                    ok = True
                except OSError:
                    ok = False
                if ok != self._network_ok:
                    self._network_ok = ok
                    def _update(is_ok=ok):
                        try:
                            if is_ok: self._net_indicator.configure(text="● Online",  text_color=GREEN)
                            else:     self._net_indicator.configure(text="● Offline", text_color=RED)
                            if not is_ok: self.show_toast("Network connection lost — retrying…","warning")
                        except Exception: pass
                    self.after(0, _update)
                time.sleep(10)
        threading.Thread(target=_network_monitor, daemon=True).start()

    # ══════════════════════════════════════════════════════════════════════════
    # DASHBOARD + SIDEBAR NAV
    # ══════════════════════════════════════════════════════════════════════════
    _NAV_ITEMS = [
        ("server","Server",   "server"),
        ("client","Client",   "monitor"),
        ("local", "Local USB","usb"),
        ("tools", "Tools",    "gear"),
        ("about", "About",    "info"),
    ]

    def _show_dashboard(self):
        self._clear_main()
        side = ctk.CTkFrame(self.main_container, width=232, corner_radius=0, fg_color=SIDEBAR)
        side.pack(side="left", fill="y"); side.pack_propagate(False)
        ctk.CTkFrame(self.main_container, width=1, corner_radius=0, fg_color=BORDER).pack(side="left", fill="y")
        self._content_host = ctk.CTkFrame(self.main_container, fg_color="transparent")
        self._content_host.pack(side="left", fill="both", expand=True)
        self.content_frame = None

        # Footer
        foot = ctk.CTkFrame(side, fg_color="transparent")
        foot.pack(side="bottom", fill="x", padx=14, pady=14)
        ui_divider(foot).pack(fill="x", pady=(0,12))
        acct = ctk.CTkFrame(foot, fg_color="transparent")
        acct.pack(fill="x")
        ctk.CTkLabel(acct, text=(self.shared_email[:1] or "U").upper(), width=36, height=36,
                     corner_radius=18, fg_color=ACCENT_FILL, text_color="white",
                     font=F(14,"bold")).pack(side="left")
        info = ctk.CTkFrame(acct, fg_color="transparent")
        info.pack(side="left", fill="x", expand=True, padx=10)
        email = self.shared_email or "Signed in"
        ui_label(info, email if len(email)<=27 else email[:26]+"…", 11, "bold", anchor="w").pack(anchor="w")
        ok = self._network_ok
        self._net_indicator = ui_label(info, "● Online" if ok else "● Offline", 11, "bold",
                                       color=GREEN if ok else RED, anchor="w")
        self._net_indicator.pack(anchor="w")

        quick = ctk.CTkFrame(foot, fg_color="transparent")
        quick.pack(fill="x", pady=(10,0))
        self.theme_btn = ui_button(quick,"","ghost",command=self._toggle_theme,height=34,width=40,
                                   icon="sun" if self.current_theme=="Dark" else "moon")
        self.theme_btn.pack(side="left")
        ui_button(quick,"","ghost",command=self.hide_to_tray,icon="minus",height=34,width=40).pack(side="left",padx=(4,0))
        ui_button(quick,"Sign out","ghost",icon="logout",height=34,width=100,
                  command=lambda: self._confirm(
                      "Sign out?","You will need to sign in again. Attached devices will be released and sharing will stop.",
                      "Sign out", self._logout)).pack(side="right")

        # Brand
        brand = ctk.CTkFrame(side, fg_color="transparent")
        brand.pack(fill="x", padx=18, pady=(22,14))
        ctk.CTkLabel(brand, text="", image=ui_logo(36)).pack(side="left")
        t = ctk.CTkFrame(brand, fg_color="transparent")
        t.pack(side="left", padx=10)
        ui_label(t, APP_NAME, 15, "bold", anchor="w").pack(anchor="w")
        ui_label(t, f"v{VERSION}", 11, color=MUTED, anchor="w").pack(anchor="w")

        self._nav_btns = {}

        def _section(text):
            ui_label(side, text, 10, "bold", color=MUTED, anchor="w").pack(fill="x", padx=22, pady=(14,4))

        for i, (key, label, icon) in enumerate(self._NAV_ITEMS):
            if i == 0: _section("SHARE & CONNECT")
            elif i == 2: _section("THIS PC")
            btn = ctk.CTkButton(side, text=f"  {label}", image=ui_icon(icon,18,MUTED),
                                compound="left", anchor="w", height=40, corner_radius=10,
                                fg_color="transparent", hover_color=HOVER, text_color=TEXT, font=F(13),
                                command=lambda k=key: self._nav_to(k))
            btn.pack(fill="x", padx=12, pady=2)
            self._nav_btns[key] = (btn, icon)

        self._nav_to("server")

    def _nav_to(self, key):
        self._active_view = key
        for k, (btn, icon) in self._nav_btns.items():
            active = (k == key)
            btn.configure(fg_color=ACCENT_SOFT if active else "transparent",
                          hover_color=ACCENT_SOFT if active else HOVER,
                          text_color=ACCENT if active else TEXT,
                          image=ui_icon(icon, 18, ACCENT if active else MUTED),
                          font=F(13, "bold" if active else "normal"))
        {"server": self._render_server_view, "client": self._render_client_view,
         "local":  self._render_local_usb_view, "tools": self._render_tools_view,
         "about":  self._render_about_view}[key]()

    def _clear_content(self):
        if getattr(self, 'content_frame', None) and self.content_frame.winfo_exists():
            self.content_frame.destroy()
        self.content_frame = ctk.CTkFrame(self._content_host, fg_color="transparent")
        self.content_frame.pack(fill="both", expand=True)

    # ══════════════════════════════════════════════════════════════════════════
    # SERVER VIEW
    # ══════════════════════════════════════════════════════════════════════════
    def _render_server_view(self):
        self._clear_content()
        cf = self.content_frame
        self._last_srv_devs_sig = None
        self._last_srv_clients_sig = None
        self._page_header(cf, "Share USB devices",
                          f"Devices plugged into {self.srv_comp_name} can be sent to any signed-in client.",
                          badge=("Active","success"), badge_attr="_srv_badge")

        stats = ctk.CTkFrame(cf, fg_color="transparent")
        stats.pack(fill="x", padx=28, pady=(0,14))
        stats.grid_columnconfigure(0, weight=3, uniform="stat")
        stats.grid_columnconfigure(1, weight=2, uniform="stat")

        tcard = ui_card(stats); tcard.grid(row=0, column=0, sticky="nsew", padx=(0,6))
        trow  = ctk.CTkFrame(tcard, fg_color="transparent"); trow.pack(fill="x", padx=16, pady=(12,12))
        ui_icon_tile(trow, "globe", size=38, icon_size=18).pack(side="left")
        tcol = ctk.CTkFrame(trow, fg_color="transparent"); tcol.pack(side="left", fill="x", expand=True, padx=12)
        ui_label(tcol, "Tunnel address", 11, color=MUTED, anchor="w").pack(anchor="w")
        self._srv_tunnel_lbl = ui_label(tcol, "Starting…", 12, "bold", color=YELLOW, anchor="w",
                                        wraplength=300, justify="left", font=(MONO_FAMILY,12,"bold"))
        self._srv_tunnel_lbl.pack(anchor="w")
        if self.srv_tunnel_url:
            self._srv_tunnel_lbl.configure(text=self.srv_tunnel_url, text_color=ACCENT)

        def _copy_url():
            if self.srv_tunnel_url:
                self.clipboard_clear(); self.clipboard_append(self.srv_tunnel_url)
                self.show_toast("Tunnel address copied","success",1800)
            else: self.show_toast("No tunnel address yet","warning",2200)
        ui_button(trow,"","ghost",command=_copy_url,icon="copy",width=34,height=34).pack(side="right")

        icard = ui_card(stats); icard.grid(row=0, column=1, sticky="nsew", padx=(6,0))
        irow  = ctk.CTkFrame(icard, fg_color="transparent"); irow.pack(fill="x", padx=16, pady=(12,12))
        ui_icon_tile(irow, "monitor", size=38, icon_size=18).pack(side="left")
        icol = ctk.CTkFrame(irow, fg_color="transparent"); icol.pack(side="left", padx=12)
        ui_label(icol, "Local IP", 11, color=MUTED, anchor="w").pack(anchor="w")
        ui_label(icol, self.srv_local_ip, 12, "bold", anchor="w",
                 font=(MONO_FAMILY,12,"bold")).pack(anchor="w")

        eng_card = ui_card(cf); eng_card.pack(fill="x", padx=28, pady=(0,14))
        eng_row = ctk.CTkFrame(eng_card, fg_color="transparent"); eng_row.pack(fill="x", padx=16, pady=10)
        ui_label(eng_row, "USB Engine", 13, "bold").pack(side="left", padx=(0,12))

        self._usbdk_status_lbl = ui_label(eng_row, "", 11, color=MUTED)
        self._usbdk_install_btn = ui_button(eng_row, "Install UsbDk Driver", "primary", height=30, width=150, command=lambda: None)

        def _refresh_usbdk_badge():
            if not hasattr(self, "_usbdk_status_lbl") or not self._usbdk_status_lbl.winfo_exists():
                return
            if self.srv_engine != "bhavyawire":
                self._usbdk_status_lbl.pack_forget()
                self._usbdk_install_btn.pack_forget()
                return
            if is_usbdk_operational():
                self._usbdk_status_lbl.configure(text="UsbDk Driver: Active", text_color=GREEN)
                self._usbdk_status_lbl.pack(side="left", padx=(12, 0))
                self._usbdk_install_btn.pack_forget()
            elif is_usbdk_installed():
                self._usbdk_status_lbl.configure(text="UsbDk installed — Restart PC once to activate", text_color=YELLOW)
                self._usbdk_status_lbl.pack(side="left", padx=(12, 0))
                self._usbdk_install_btn.pack_forget()
            else:
                self._usbdk_status_lbl.configure(text="UsbDk Driver missing (required for capture)", text_color=YELLOW)
                self._usbdk_status_lbl.pack(side="left", padx=(12, 8))
                self._usbdk_install_btn.pack(side="left")

        def _install_usbdk_now():
            self._usbdk_install_btn.configure(state="disabled", text="Installing…")
            def _job():
                ok = install_usbdk_driver()
                if ok:
                    self.bhavya_usb._init_libusb()
                def _ui():
                    if hasattr(self, "_usbdk_install_btn") and self._usbdk_install_btn.winfo_exists():
                        self._usbdk_install_btn.configure(state="normal", text="Install UsbDk Driver")
                    _refresh_usbdk_badge()
                    err_msg = get_last_usbdk_error() or "Admin needed"
                    if ok and is_usbdk_operational():
                        self.show_toast("UsbDk Driver installed & active!", "success")
                    elif ok:
                        self.show_toast("UsbDk installed! Please restart your PC once to activate it.", "warning", 6000)
                    else:
                        self.show_toast(f"UsbDk install failed ({err_msg}).", "error")
                    if ok:
                        self._srv_refresh_devices()
                self.after(0, _ui)
            threading.Thread(target=_job, daemon=True).start()

        self._usbdk_install_btn.configure(command=_install_usbdk_now)

        def _on_engine_select(choice):
            new_eng = "bhavyawire" if "BhavyaWire" in choice else "usbip"
            if new_eng != getattr(self, 'srv_engine', 'bhavyawire'):
                if new_eng == "bhavyawire" and self.srv_running and not self.bhavya_usb.start_server():
                    self._srv_engine_combo.set(eng_options[1])
                    self.show_toast("BhavyaWire could not start. Check UsbDk and port 3245.", "error")
                    return
                try:
                    self.srv_usb.unbind_all()
                except Exception:
                    pass
                if self.srv_engine == "bhavyawire":
                    self.bhavya_usb.stop_server()
                self.srv_engine = new_eng
                self.srv_usb = self.bhavya_usb if new_eng == "bhavyawire" else self.usbip_srv
                if self.srv_running and self.srv_tunnel.alive():
                    self.srv_tunnel.stop()      # restart tunnel on the new engine's port
                s_cfg = load_srv_cfg(); s_cfg["engine"] = new_eng; save_srv_cfg(s_cfg)
                _refresh_usbdk_badge()
                self.show_toast(f"Engine switched to: {choice}", "success", 2500)
                self._srv_refresh_devices()

        eng_options = [
            "BhavyaWire Engine (Custom UsbDk Low Latency)",
            "USB/IP Engine (Classic Free & Multi-Device)",
        ]
        curr_choice = eng_options[0] if getattr(self, 'srv_engine', 'bhavyawire') == "bhavyawire" else eng_options[1]
        self._srv_engine_combo = ctk.CTkOptionMenu(
            eng_row, values=eng_options, command=_on_engine_select,
            font=(FONT_FAMILY, 11), fg_color=PANEL_ALT, button_color=ACCENT_FILL,
            button_hover_color=ACCENT_FILL_HOV, text_color=TEXT, width=350, height=32
        )
        self._srv_engine_combo.set(curr_choice)
        self._srv_engine_combo.pack(side="left")
        _refresh_usbdk_badge()

        sel = ui_card(cf); sel.pack(fill="x", padx=28, pady=(0,14))
        srow = ctk.CTkFrame(sel, fg_color="transparent"); srow.pack(fill="x", padx=16, pady=10)
        ui_label(srow, "Send to", 13, "bold").pack(side="left", padx=(0,12))
        ui_button(srow,"","ghost",command=self._srv_load_clients,icon="refresh",width=34,height=34).pack(side="right")
        self._srv_client_btn_frame = ui_scroll(srow, height=40, orientation="horizontal")
        self._srv_client_btn_frame.pack(side="left", fill="x", expand=True)
        self._srv_push_target = {"id":"","name":""}
        self._srv_client_btns = {}
        self.after(200, self._srv_load_clients)

        wrap = ctk.CTkFrame(cf, fg_color="transparent")
        wrap.pack(fill="both", expand=True, padx=28, pady=(0,20))
        self._srv_log_box, self._srv_hist_box = self._build_activity_panel(wrap, "srv")

        dh = ctk.CTkFrame(wrap, fg_color="transparent"); dh.pack(fill="x", pady=(0,6))
        ui_label(dh, "USB devices", 15, "bold").pack(side="left")
        self._srv_dev_lbl = ui_label(dh, "Scanning…", 12, color=MUTED); self._srv_dev_lbl.pack(side="left", padx=12)
        ui_button(dh,"Refresh","secondary",command=self._srv_refresh_devices,icon="refresh",height=30,width=96).pack(side="right")

        self._srv_dev_scroll = ui_scroll(wrap); self._srv_dev_scroll.pack(fill="both", expand=True)
        self._srv_refresh_devices()

    def _srv_load_clients(self):
        if not hasattr(self,"_srv_client_btn_frame") or not self._srv_client_btn_frame.winfo_exists(): return
        auth = self.srv_auth

        def _fetch():
            try:
                url = f"{RTDB_URL}/users/{auth.uid}/clients.json?auth={auth.id_token}"
                r = requests.get(url, timeout=8)
                if r.status_code != 200: return []
                now  = http_date_to_epoch(r) or time.time()
                data = r.json() or {}
                return [{"id":cid,"name":cdata.get("name",cid)}
                        for cid,cdata in data.items()
                        if isinstance(cdata,dict) and cdata.get("online",False) and is_fresh(cdata,now,90)]
            except Exception: return []

        def _done(clients):
            if not hasattr(self,"_srv_client_btn_frame") or not self._srv_client_btn_frame.winfo_exists(): return
            clients = [c for c in clients if c["id"] != self._my_client_id]   # a PC can't send to itself
            csig = sorted((c["id"], c["name"]) for c in clients)
            if csig == getattr(self, "_last_srv_clients_sig", None):
                return
            self._last_srv_clients_sig = csig
            for w in self._srv_client_btn_frame.winfo_children(): w.destroy()
            self._srv_client_btns = {}
            ids = {c["id"] for c in clients}
            if self._srv_push_target.get("id") not in ids:                     # selection went offline / none yet
                self._srv_push_target = ({"id":clients[0]["id"],"name":clients[0]["name"]}
                                         if len(clients) == 1 else {"id":"","name":""})
            for cl in clients:
                btn = ctk.CTkButton(self._srv_client_btn_frame, text=cl["name"], height=32,
                                    corner_radius=16, border_width=1, font=F(12))
                btn.configure(command=lambda c=cl: self._srv_select_client(c))
                btn.pack(side="left", padx=4)
                self._srv_client_btns[cl["id"]] = btn
            self._srv_style_chips()
            if not clients:
                ui_label(self._srv_client_btn_frame,
                         "No clients online. Ask them to open BhavyaUSBIP.", 12, color=MUTED).pack(side="left",padx=10)

        def _bg():
            clients = _fetch()                              # network call stays OFF the UI thread
            self.after(0, lambda: _done(clients))
        threading.Thread(target=_bg, daemon=True).start()

    def _srv_style_chips(self):
        sel_id = self._srv_push_target.get("id","")
        for cid, btn in self._srv_client_btns.items():
            if cid == sel_id:
                btn.configure(fg_color=ACCENT_FILL, hover_color=ACCENT_FILL_HOV,
                              text_color="white", border_color=ACCENT_FILL, font=F(12,"bold"))
            else:
                btn.configure(fg_color="transparent", hover_color=HOVER,
                              text_color=TEXT, border_color=BORDER, font=F(12))

    def _srv_select_client(self, cl: dict):
        self._srv_push_target = cl; self._srv_style_chips()
        self.show_toast(f"Target: {cl['name']}", "info", 2000)

    def _srv_refresh_devices(self):
        if not hasattr(self,"_srv_dev_scroll") or not self._srv_dev_scroll.winfo_exists(): return
        usb = self.srv_usb
        self._last_srv_devs_sig = None
        if hasattr(self, "_srv_sync_now"):
            self._srv_sync_now.set()
        def _bg():
            devices = usb.list_devices()                    # usbipd subprocess: keep off the UI thread
            self.after(0, lambda: self._srv_render_devices(devices, force=True))
        threading.Thread(target=_bg, daemon=True).start()

    def _srv_render_devices(self, devices, force=False):
        if not hasattr(self,"_srv_dev_scroll") or not self._srv_dev_scroll.winfo_exists(): return
        if devices is None:
            if force:
                self.show_toast("Could not read USB devices (usbipd busy?). Press Refresh again.","warning",3500)
            return
        sig = [(d.get("bus_id",""), d.get("name",""), d.get("category",""), d.get("vid_pid",""), d.get("status","")) for d in devices]
        count = len(devices)
        if hasattr(self,'_srv_dev_lbl') and self._srv_dev_lbl.winfo_exists():
            self._srv_dev_lbl.configure(
                text=f"{count} device{'s' if count!=1 else ''}  •  live {time.strftime('%H:%M:%S')}")
        if not force and sig == getattr(self, "_last_srv_devs_sig", None):
            return
        self._last_srv_devs_sig = sig
        for w in self._srv_dev_scroll.winfo_children(): w.destroy()
        if not devices:
            self._empty_state(self._srv_dev_scroll,"usb","No USB devices found",
                              "Plug a device into this PC — it appears automatically."); return
        for dev in devices: self._make_srv_device_card(dev)

    def _make_srv_device_card(self, dev):
        bus_id  = dev.get("bus_id","")
        name    = dev.get("name","USB Device")
        vid_pid = dev.get("vid_pid","")
        status  = dev.get("status","available")
        if status == "in_use":    badge, kind, border = "In use",   "success", GREEN
        elif status == "shared":  badge, kind, border = "Shared",   "info",    ACCENT
        else:                     badge, kind, border = "Not shared","neutral", None

        if status == "in_use":
            actions = [dict(text="Recall", kind="danger", icon="arrow_left",
                            cmd=lambda d=dev, n=name: self._confirm(
                                "Recall device?",
                                f"{n} will be detached from the client and returned to this PC.",
                                "Recall", lambda: self._srv_push_cmd(d,"disconnect")))]
        else:
            actions = [dict(text="Send to client", kind="primary", icon="send",
                            cmd=lambda d=dev: self._srv_push_cmd(d,"connect"))]
        more = []
        if status == "shared":
            more.append(dict(text="Unshare", kind="warn",
                             cmd=lambda d=dev: self._srv_toggle_share(d,False)))
        elif status == "available":
            more.append(dict(text="Share only (don't send)", kind="secondary",
                             cmd=lambda d=dev: self._srv_toggle_share(d,True)))
        cat     = dev.get("category","")
        sub     = f"{cat}   •   Bus {bus_id}   •   {vid_pid}" if cat else f"Bus {bus_id}   •   {vid_pid}"
        self._build_device_card(self._srv_dev_scroll, name, sub,
                                device_icon_name(f"{name} {cat}"), badge, kind, actions, more, border=border)

    def _srv_toggle_share(self, dev, share: bool):
        bus_id = dev.get("bus_id",""); name = dev.get("name","Device")
        slog   = logging.getLogger("Server")
        def _task():
            ok = self.srv_usb.bind(bus_id) if share else self.srv_usb.unbind(bus_id)
            action = ("Shared" if share else "Unshared") if ok else ("Share" if share else "Unshare") + " failed"
            slog.info(f"{'✅' if ok else '❌'} {action}: {name} ({bus_id})")
            self.after(0, lambda: self.show_toast(f"{action}: {name}", "success" if ok else "error"))
            if hasattr(self, "_srv_sync_now"):
                self._srv_sync_now.set()
            self.after(300, self._srv_refresh_devices)
        threading.Thread(target=_task, daemon=True).start()

    def _srv_push_cmd(self, dev, cmd: str):
        bus_id = dev.get("bus_id",""); name = dev.get("name","Device")
        doc_id = bus_id.replace("-","_").replace(".","_")
        slog   = logging.getLogger("Server")
        target = getattr(self,"_srv_push_target",{"id":"","name":""})
        target_id, target_name = target.get("id",""), target.get("name","")

        if not self.srv_db:
            self.show_toast("Not connected to Firebase yet. Please wait.","warning"); return

        if cmd == "connect":
            if not target_id:
                self.show_toast("Select a client under 'Send to' first.","warning"); return
            if target_id == self._my_client_id:
                self.show_toast("A device cannot be sent to the same PC.","warning"); return
            self.show_toast(f"Sending to {target_name}: {name}…","info",3000)
        else:
            self.show_toast(f"Recalling: {name}…","info",3000)

        def _task():
            ts = time.strftime("%H:%M:%S")
            if cmd == "connect":
                ok = self.srv_usb.bind(bus_id)
                if not ok:
                    slog.error(f"❌ Bind failed for {name}")
                    self.after(0,lambda: self.show_toast(f"Bind failed for {name}.","error")); return
                # ✅ FIX: lock protects against sync_usb() overwriting this write
                with self._usb_sync_lock:
                    self.srv_db.set_sub("computers",self.srv_comp_id,"usb_devices",doc_id,{
                        "command":"connect","command_status":"done","status":"in_use",
                        "name":name,"bus_id":bus_id,"vid_pid":dev.get("vid_pid",""),
                        "target_client_id":target_id,"attached_client_id":"",
                        "command_issued_at_ms":{".sv":"timestamp"}})  # ✅ timestamp for stale-command guard
                entry = f"[{ts}] 🚀 Pushed → {target_name}: {name} ({bus_id})"
                slog.info(entry); self.srv_history.append(entry)
                if hasattr(self,'_srv_hist_box') and self._srv_hist_box.winfo_exists():
                    self._append_box(self._srv_hist_box,entry)
                self.after(0,lambda: self.show_toast(f"{name} sent to {target_name}.","success"))

            elif cmd == "disconnect":
                # recall from whoever actually HOLDS the device (not whichever chip is selected now)
                cur = self.srv_db.get_doc("computers",self.srv_comp_id,"usb_devices",doc_id) or {}
                holder = cur.get("attached_client_id") or cur.get("target_client_id") or target_id
                with self._usb_sync_lock:
                    self.srv_db.set_sub("computers",self.srv_comp_id,"usb_devices",doc_id,{
                        "command":"disconnect","command_status":"done","target_client_id":holder})
                for _ in range(20):
                    time.sleep(1)
                    cur = self.srv_db.get_doc("computers",self.srv_comp_id,"usb_devices",doc_id)
                    if cur is not None and cur.get("command") == "none": break
                else:
                    slog.warning("No client acknowledged the recall — unbinding anyway")
                self.srv_usb.unbind(bus_id)
                with self._usb_sync_lock:
                    self.srv_db.set_sub("computers",self.srv_comp_id,"usb_devices",doc_id,{
                        "command":"none","command_status":"done","status":"available","target_client_id":""})
                entry = f"[{ts}] ↩️  Recalled from {holder or 'client'}: {name} ({bus_id})"
                slog.info(entry); self.srv_history.append(entry)
                if hasattr(self,'_srv_hist_box') and self._srv_hist_box.winfo_exists():
                    self._append_box(self._srv_hist_box,entry)
                self.after(0,lambda: self.show_toast(f"{name} recalled.","info"))

            if hasattr(self, "_srv_sync_now"):
                self._srv_sync_now.set()
            self.after(400, self._srv_refresh_devices)

        threading.Thread(target=_task, daemon=True).start()

    def _server_loop(self, gen):
        slog  = logging.getLogger("Server")
        db, usb, tunnel = self.srv_db, self.srv_usb, self.srv_tunnel
        alive = lambda: self.srv_running and gen == self._gen
        slog.info("🌐 Starting Cloudflare Tunnel…")

        engine = getattr(self, 'srv_engine', 'bhavyawire')
        if engine == 'bhavyawire':
            srv_port = BHAVYAWIRE_PORT
            while alive() and self.srv_engine == "bhavyawire" and not self.bhavya_usb.start_server():
                slog.error("BhavyaWire unavailable. Check the USB backend and port %s", srv_port)
                self.srv_tunnel_url = ""
                db.update("computers", self.srv_comp_id, {
                    "online": False, "tunnel_online": False, "tunnel_address": ""})
                self.after(0, lambda: self.show_toast("BhavyaWire offline. Retrying in 15 seconds.", "error"))
                for _ in range(15):
                    if not alive() or self.srv_engine != "bhavyawire":
                        break
                    time.sleep(1)
            if not alive():
                return
            if self.srv_engine != "bhavyawire":
                return self._server_loop(gen)
            op = is_usbdk_operational()
            slog.info(f"⚡ BhavyaWire Server active on port {srv_port} (UsbDk={op})")
            if is_usbdk_installed() and not op:
                slog.warning("⚠️ UsbDk installed but pending reboot — please restart PC once for full USB capture.")
        elif engine == 'virtualhere':
            srv_port = 7575
        else:
            srv_port = 3240
        if engine == 'virtualhere' and hasattr(self, 'vh_engine'):
            self.vh_engine.start_server(srv_port)
            # Start background VH → Firebase device sync (every 10 s)
            def _vh_device_sync_loop():
                time.sleep(3)   # Give VH server 3 s to boot
                while alive():
                    try:
                        self.vh_engine.sync_devices_to_firebase(
                            db, self.srv_comp_id,
                            lock=getattr(self, '_usb_sync_lock', None)
                        )
                    except Exception as _e:
                        _srv_log.debug(f"VH sync error: {_e}")
                    for _ in range(100):   # 10 s interruptible sleep
                        if not alive(): break
                        time.sleep(0.1)
            threading.Thread(target=_vh_device_sync_loop, daemon=True,
                             name="vh-fb-sync").start()
            slog.info("VirtualHere Firebase sync thread started.")
        retry = 0
        while retry < 3 and alive():
            self.srv_tunnel_url = tunnel.start(port=srv_port) or ""
            if self.srv_tunnel_url: break
            retry += 1
            if retry < 3: slog.warning(f"Tunnel attempt {retry} failed. Retrying in 5s…"); time.sleep(5)

        if not alive(): tunnel.stop(); return

        if self.srv_tunnel_url:
            if hasattr(self,'_srv_tunnel_lbl') and self._srv_tunnel_lbl.winfo_exists():
                self.after(0, lambda: self._srv_tunnel_lbl.configure(text=self.srv_tunnel_url,text_color=ACCENT))
            slog.info(f"✅ Tunnel active: {self.srv_tunnel_url}")
            self.after(0, lambda: self.show_toast("Cloudflare Tunnel is active!","success"))
        else:
            if hasattr(self,'_srv_tunnel_lbl') and self._srv_tunnel_lbl.winfo_exists():
                self.after(0, lambda: self._srv_tunnel_lbl.configure(text="Tunnel unavailable (LAN only)",text_color=YELLOW))
            slog.warning("⚠️ Tunnel unavailable — running in LAN mode")
            self.after(0, lambda: self.show_toast("Running in LAN-only mode","warning"))

        for attempt in range(5):
            ok = db.set("computers", self.srv_comp_id, {
                "name": self.srv_comp_name, "online": True,
                # ✅ FIX: include tunnel_online flag
                "tunnel_online": bool(self.srv_tunnel_url),
                "tunnel_address": self.srv_tunnel_url, "local_ip": self.srv_local_ip,
                "engine": getattr(self, 'srv_engine', 'bhavyawire'),
                "hostname": socket.gethostname(), "os": platform.version(), "version": VERSION,
                "last_seen": int(time.time()), "last_seen_ms": {".sv":"timestamp"}})
            if ok: break
            slog.warning(f"Registration attempt {attempt+1} failed. Retrying…"); time.sleep(3)
        slog.info(f"✅ Server registered: {self.srv_comp_name}")

        synced = {}                       # did -> (signature, time written): only CHANGED devices are re-written
        known_ids = set(); last_cleanup = [0.0]
        def sync_usb():
            try:
                devices = self.srv_usb.list_devices()
                if devices is None: return            # usbipd hiccup: never wipe what clients already see
                now = time.time(); current = set()
                for d in devices:
                    did = d["bus_id"].replace("-","_").replace(".","_"); current.add(did)
                    sig = (d["name"], d.get("category",""), d["bus_id"], d["vid_pid"], d["status"]); prev = synced.get(did)
                    if prev and prev[0] == sig and now - prev[1] < 120: continue
                    with self._usb_sync_lock:         # lock prevents a race with push-command writes
                        ok = db.set_sub("computers",self.srv_comp_id,"usb_devices",did,{
                            "name":d["name"],"category":d.get("category",""),"bus_id":d["bus_id"],"vid_pid":d["vid_pid"],"status":d["status"]})
                    if ok: synced[did] = (sig, now)
                if current != known_ids or now - last_cleanup[0] > 60:
                    for doc in db.get_sub_docs("computers",self.srv_comp_id,"usb_devices"):
                        doc_id = doc.get("_id")
                        if doc_id and doc_id not in current:
                            db.delete_sub("computers",self.srv_comp_id,"usb_devices",doc_id); synced.pop(doc_id, None)
                    known_ids.clear(); known_ids.update(current); last_cleanup[0] = now
                self._srv_inuse = sum(1 for d in devices if d["status"] == "in_use")
                ui_sig = [(d.get("bus_id",""), d.get("name",""), d.get("category",""), d.get("vid_pid",""), d.get("status","")) for d in devices]
                if ui_sig != getattr(self, "_last_srv_devs_sig", None):
                    if hasattr(self,'_srv_dev_scroll') and self._srv_dev_scroll.winfo_exists():
                        self.after(0, lambda devs=devices: self._srv_render_devices(devs))
                count = len(devices)
                if hasattr(self,'_srv_dev_lbl') and self._srv_dev_lbl.winfo_exists():
                    self.after(0, lambda c=count: self._srv_dev_lbl.configure(
                        text=f"{c} device{'s' if c!=1 else ''}  •  live {time.strftime('%H:%M:%S')}"))
            except Exception as e: slog.warning(f"USB sync error: {e}")

        sync_usb()

        def _on_command_inner(doc):
            cmd=doc.get("command"); cmd_status=doc.get("command_status","done")
            bus_id=doc.get("bus_id"); name=doc.get("name","Device"); doc_id=doc.get("_id")
            if not bus_id or not doc_id: return
            ts = time.strftime("%H:%M:%S")

            if cmd == "connect" and cmd_status == "pending":
                slog.info(f"📥 Bind request: {name} ({bus_id})")
                ok = self.srv_usb.bind(bus_id)
                with self._usb_sync_lock:
                    db.set_sub("computers",self.srv_comp_id,"usb_devices",doc_id,{
                        "command_status":"done" if ok else "error","status":"shared" if ok else "available"})
                entry = f"[{ts}] {'✅ Bound' if ok else '❌ Bind failed'}: {name} ({bus_id})"
                slog.info(entry); self.srv_history.append(entry)
                if hasattr(self,'_srv_hist_box') and self._srv_hist_box.winfo_exists():
                    self._append_box(self._srv_hist_box,entry)
                if ok: self.after(0, lambda: self.show_toast(f"Device bound: {name}","success"))

            elif cmd == "disconnect" and cmd_status == "pending":
                slog.info(f"📥 Unbind request: {name} ({bus_id})")
                ok = self.srv_usb.unbind(bus_id)
                with self._usb_sync_lock:
                    db.set_sub("computers",self.srv_comp_id,"usb_devices",doc_id,{
                        "command_status":"done" if ok else "error","status":"available" if ok else "in_use"})
                entry = f"[{ts}] {'⏏️  Unbound' if ok else '❌ Unbind failed'}: {name} ({bus_id})"
                slog.info(entry); self.srv_history.append(entry)
                if hasattr(self,'_srv_hist_box') and self._srv_hist_box.winfo_exists():
                    self._append_box(self._srv_hist_box,entry)

            elif cmd in ("disable_on_server","enable_on_server") and cmd_status == "pending":
                bind_op = (cmd == "disable_on_server")
                ok = self.srv_usb.bind(bus_id) if bind_op else self.srv_usb.unbind(bus_id)
                with self._usb_sync_lock:
                    db.set_sub("computers",self.srv_comp_id,"usb_devices",doc_id,{
                        "command_status":"done" if ok else "error",
                        "status":("shared" if bind_op else "available") if ok else ("available" if bind_op else "shared"),
                        "command":"none"})
                label = "Disabled" if bind_op else "Enabled"
                entry = f"[{ts}] 🔌 {label} on server: {name}" if ok else f"[{ts}] ❌ {label} failed: {name}"
                slog.info(entry); self.srv_history.append(entry)
                if hasattr(self,'_srv_hist_box') and self._srv_hist_box.winfo_exists():
                    self._append_box(self._srv_hist_box,entry)

        def on_command(doc):
            try: _on_command_inner(doc)
            finally:
                synced.pop(doc.get("_id"), None)     # re-sync this device's real state immediately
                self._srv_sync_now.set()

        threading.Thread(target=db.listen,
                         args=("computers",self.srv_comp_id,"usb_devices",on_command),
                         kwargs={"should_stop":lambda: not alive()}, daemon=True).start()

        # Instant USB hardware plug/unplug watcher + live online-client stream
        _start_usb_hotplug_watcher(lambda: self._srv_sync_now.set(), should_stop=lambda: not alive())
        threading.Thread(target=db.stream,
                         args=("clients", lambda _ev: self.after(0, self._srv_load_clients)),
                         kwargs={"should_stop": lambda: not alive()},
                         daemon=True, name="rtdb-clients-sse").start()

        tick = 0
        next_tunnel_retry = time.monotonic() + 55
        last_hb = 0.0
        while alive():
            cur_eng = getattr(self, 'srv_engine', 'bhavyawire')
            wait_s = 1.5 if cur_eng == 'bhavyawire' else 2.5
            self._srv_sync_now.wait(timeout=wait_s)
            self._srv_sync_now.clear()
            if not alive():
                break
            tick += 1
            sync_usb()
            now = time.time()
            if (self.srv_tunnel_url and not tunnel.alive()) or (not self.srv_tunnel_url and time.monotonic() >= next_tunnel_retry):
                slog.warning("⚠️ Tunnel down — restarting…" if self.srv_tunnel_url else "Retrying the internet tunnel…")
                old_url = self.srv_tunnel_url
                cur_port = BHAVYAWIRE_PORT if cur_eng == 'bhavyawire' else (7575 if cur_eng == 'virtualhere' else 3240)
                self.srv_tunnel_url = tunnel.start(port=cur_port) or ""
                next_tunnel_retry = time.monotonic() + 55
                if self.srv_tunnel_url and self.srv_tunnel_url != old_url:
                    slog.info("🌐 New tunnel address - connected clients will reconnect automatically")
                if hasattr(self,'_srv_tunnel_lbl') and self._srv_tunnel_lbl.winfo_exists():
                    self.after(0,lambda: self._srv_tunnel_lbl.configure(
                        text=self.srv_tunnel_url or "Tunnel unavailable (LAN only)",
                        text_color=ACCENT if self.srv_tunnel_url else YELLOW))
            if now - last_hb >= 5.0:
                last_hb = now
                if tick % 3 == 0:
                    self.after(0, self._srv_load_clients)
                try:
                    db.set("computers",self.srv_comp_id,{
                        "name":self.srv_comp_name,"online":True,"tunnel_online":bool(self.srv_tunnel_url),
                        "tunnel_address":self.srv_tunnel_url,"local_ip":self.srv_local_ip,
                        "engine":cur_eng,
                        "last_seen":int(time.time()),"last_seen_ms":{".sv":"timestamp"},"version":VERSION})
                except Exception: pass

    # ══════════════════════════════════════════════════════════════════════════
    # CLIENT VIEW
    # ══════════════════════════════════════════════════════════════════════════
    def _render_client_view(self):
        self._clear_content()
        self._last_comps_state = None; self._last_devs_state = None
        cf = self.content_frame
        self._page_header(cf,"Connect to a server",
                          "Pick a server on the left, then attach its USB devices to this PC.")
        split = ctk.CTkFrame(cf, fg_color="transparent")
        split.pack(fill="both", expand=True, padx=28, pady=(0,20))

        left = ui_card(split, width=232); left.pack(side="left", fill="y", padx=(0,16))
        left.pack_propagate(False)
        ui_label(left,"SERVERS",10,"bold",color=MUTED,anchor="w").pack(anchor="w",padx=18,pady=(16,6))
        self._cli_comp_scroll = ui_scroll(left)
        self._cli_comp_scroll.pack(fill="both", expand=True, padx=8, pady=(0,8))

        right = ctk.CTkFrame(split, fg_color="transparent"); right.pack(side="left",fill="both",expand=True)
        self._cli_log_box, self._cli_hist_box = self._build_activity_panel(right,"cli")

        top = ctk.CTkFrame(right, fg_color="transparent"); top.pack(fill="x",pady=(0,8))
        self._cli_srv_info = ui_label(top,"Select a server",16,"bold",color=MUTED,anchor="w")
        self._cli_srv_info.pack(side="left")
        self._cli_srv_badge = ui_badge(top,"Online","success")

        # Smart Auto-Mount Switch (VirtualHere-inspired)
        def _toggle_auto_mount():
            val = self._auto_mount_var.get()
            self.cli_auto_mount = val
            c_cfg = load_cli_cfg(); c_cfg["auto_mount"] = val; save_cli_cfg(c_cfg)
            self.show_toast(f"Auto-Mount: {'ON' if val else 'OFF'}", "info", 1800)
            if val and hasattr(self, 'vh_engine'):
                self.vh_engine.auto_use_all()

        self._auto_mount_var = ctk.BooleanVar(value=getattr(self, 'cli_auto_mount', False))
        self._auto_mount_switch = ctk.CTkSwitch(
            top, text="Auto-Mount", variable=self._auto_mount_var,
            command=_toggle_auto_mount, font=(FONT_FAMILY, 11, "bold"),
            progress_color=GREEN_FILL[1], button_color="#FFFFFF"
        )
        self._auto_mount_switch.pack(side="right", padx=(10, 0))

        self._cli_dev_scroll = ui_scroll(right); self._cli_dev_scroll.pack(fill="both",expand=True)
        self._refresh_computers_ui(); self._refresh_devices_ui(); self.cli_poll_event.set()

    def _client_poll_loop(self, gen):
        clog = logging.getLogger("Client")
        cli_db, cli_usb = self.cli_db, self.cli_usb
        alive = lambda: self.cli_running and gen == self._gen
        clog.info("👀 Client listener started — polling for device commands…")
        # ✅ FIX: Record the time this client session started.
        # We ignore any "connect" commands that were issued BEFORE we connected,
        # so stale Firebase records never auto-attach devices.
        self._cli_session_start = time.time()

        # Real-time Firebase SSE stream wakes client immediately on any server/device/command change
        threading.Thread(
            target=cli_db.stream,
            args=("computers", lambda _ev: self.cli_poll_event.set()),
            kwargs={"should_stop": lambda: not alive()},
            daemon=True,
            name="rtdb-cli-sse",
        ).start()

        while alive():
            try:
                # A PC never connects to its OWN devices (that attached them to the server itself).
                computers = [c for c in cli_db.get_list("computers") if c.get("_id") != self.srv_comp_id]
                self.cli_computers = computers
                for comp in computers:
                    comp_id = comp.get("_id","")
                    if not self._is_online(comp): continue
                    if not (comp.get("tunnel_address") or comp.get("local_ip")): continue
                    host = self._pick_host(comp)
                    try:
                        devices = cli_db.get_list(f"computers/{comp_id}/usb_devices")
                        self.cli_dev_cache[comp_id] = devices
                    except Exception:
                        devices = self.cli_dev_cache.get(comp_id,[])

                    # Smart Auto-Mount — DISABLED by default; only runs if user explicitly enables it
                    # Devices must be connected manually via the "Connect" button.
                    if getattr(self, 'cli_auto_mount', False) and alive():
                        for dev in devices:
                            b_id = dev.get("bus_id", "")
                            d_akey = f"{comp_id}:{b_id}"
                            d_status = dev.get("status", "available")
                            d_cmd = dev.get("command")
                            d_attached = dev.get("attached_client_id")
                            # Extra guard: never auto-mount if user has not explicitly opted in
                            if not getattr(self, 'cli_auto_mount', False):
                                break
                            if d_status == "available" and not d_attached and not d_cmd and d_akey not in self.cli_attached and d_akey not in self._user_released:
                                clog.info(f"⚡ Auto-Mounting (user-enabled): {dev.get('name', 'Device')} ({b_id})")
                                self._send_cmd(dev, comp_id, "connect")

                    for dev in devices:
                        cmd=dev.get("command"); cmd_status=dev.get("command_status","done")
                        bus_id=dev.get("bus_id",""); name=dev.get("name","Device")
                        akey=f"{comp_id}:{bus_id}"

                        target = dev.get("target_client_id","")
                        holder = dev.get("attached_client_id","")
                        my_id  = self._my_client_id
                        # Only the PC a command is ADDRESSED to may act on it. Untargeted commands are
                        # ignored, so several PCs can never race for (or steal) one device.
                        mine = (target == my_id)

                        # ✅ FIX: Stale command guard — ignore commands that were issued BEFORE
                        # this client session started. This prevents old Firebase records from
                        # auto-connecting devices when a client first opens the app.
                        cmd_issued_at_ms = dev.get("command_issued_at_ms", 0) or 0
                        cmd_session_start_ms = getattr(self, '_cli_session_start', 0) * 1000
                        cmd_is_stale = (cmd_issued_at_ms > 0 and cmd_issued_at_ms < cmd_session_start_ms)

                        if cmd == "connect" and cmd_status == "done" and mine:
                            # ✅ FIX: Skip stale commands issued before this client session started
                            if cmd_is_stale:
                                clog.info(f"⏭️  Skipping stale connect command for {name} (issued before session start)")
                            elif bus_id and akey not in self.cli_attached and alive():
                                clog.info(f"🔌 Connecting: {name} via {host}")
                                self._user_released.pop(akey, None); self._conn.pop(akey, None)
                                if self._attach_for_comp(host, bus_id, comp):
                                    self.cli_attached[akey] = host
                                    self._conn[akey] = {"state": "ok", "since": time.time(), "fails": 0}
                                    ts = time.strftime("%H:%M:%S")
                                    entry = f"[{ts}] ✅ Connected: {name} ({bus_id})"
                                    self.cli_history.append(entry)
                                    if hasattr(self,'_cli_hist_box') and self._cli_hist_box.winfo_exists():
                                        self._append_box(self._cli_hist_box,entry)
                                    self.after(0,lambda n=name: self.show_toast(f"USB attached: {n}","success"))
                                    try:
                                        cli_db.update(f"computers/{comp_id}/usb_devices",dev.get("_id"),
                                                      {"command":"none","attached_client_id":my_id,"status":"in_use"})
                                    except Exception: pass
                                else:
                                    try:
                                        cli_db.update(f"computers/{comp_id}/usb_devices",dev.get("_id"),
                                                      {"command_status":"error","command":"none","attached_client_id":""})
                                    except Exception: pass

                        elif cmd == "disconnect" and cmd_status in ("done","error") and (mine or holder == my_id):
                            self._user_released[akey] = time.time(); self._conn.pop(akey, None)
                            if akey in self.cli_attached:
                                used = self.cli_attached.get(akey)
                                cli_usb.detach(bus_id, used if isinstance(used, str) else host); self.cli_attached.pop(akey,None)
                                ts = time.strftime("%H:%M:%S")
                                entry = f"[{ts}] ⏏️  Disconnected: {name}"
                                self.cli_history.append(entry)
                                if hasattr(self,'_cli_hist_box') and self._cli_hist_box.winfo_exists():
                                    self._append_box(self._cli_hist_box,entry)
                                clog.info(f"⏏️  Disconnected: {name}")
                            try:
                                cli_db.update(f"computers/{comp_id}/usb_devices",dev.get("_id"),
                                              {"command":"none","attached_client_id":""})
                            except Exception: pass

                        # keep established connections alive / restore dropped ones
                        try: self._watch_connection(comp, comp_id, host, dev, cli_usb, cli_db, clog, alive)
                        except Exception as e: clog.warning(f"Watchdog error: {e}")

                if hasattr(self,'_cli_comp_scroll') and self._cli_comp_scroll.winfo_exists():
                    self.after(0, self._refresh_computers_ui)
                if self.cli_selected:
                    sel_id = self.cli_selected.get("_id")
                    for c in computers:
                        if c.get("_id") == sel_id: self.cli_selected = c; break
                    if hasattr(self,'_cli_dev_scroll') and self._cli_dev_scroll.winfo_exists():
                        self.after(0, self._refresh_devices_ui)
            except Exception as e: clog.warning(f"Poll error: {e}")
            self.cli_poll_event.wait(4.0); self.cli_poll_event.clear()

    def _refresh_computers_ui(self):
        if not hasattr(self,"_cli_comp_scroll") or not self._cli_comp_scroll.winfo_exists(): return
        state = sorted([{"id":c.get("_id"),"name":c.get("name"),"online":self._is_online(c)}
                        for c in self.cli_computers], key=lambda x: str(x.get("id")))
        sel_id = self.cli_selected.get("_id") if self.cli_selected else None
        state_str = str(state) + str(sel_id)
        if getattr(self,"_last_comps_state",None) == state_str: return
        self._last_comps_state = state_str
        for w in self._cli_comp_scroll.winfo_children(): w.destroy()
        if not self.cli_computers:
            self._empty_state(self._cli_comp_scroll,"server","No servers yet",
                              "Sign in with the same account on the PC that has the USB device."); return
        for comp in self.cli_computers:
            self._make_comp_btn(comp, self._is_online(comp),
                                self.cli_selected is not None and self.cli_selected.get("_id")==comp.get("_id"))

    def _make_comp_btn(self, comp, online, is_sel):
        frame = ctk.CTkFrame(self._cli_comp_scroll,
                             fg_color=ACCENT_SOFT if is_sel else "transparent",
                             corner_radius=10, border_width=1 if is_sel else 0, border_color=ACCENT)
        frame.pack(fill="x", pady=3, padx=2)
        ctk.CTkLabel(frame, text="", width=10, height=10, corner_radius=5,
                     fg_color=GREEN if online else MUTED).pack(side="left",padx=(12,10),pady=14)
        col = ctk.CTkFrame(frame, fg_color="transparent"); col.pack(side="left",fill="x",expand=True,pady=8)
        dn = comp.get("name","Unknown"); dn = dn if len(dn)<=18 else dn[:17]+"…"
        ui_label(col,dn,13,"bold" if is_sel else "normal",anchor="w").pack(anchor="w")
        ui_label(col,"Online" if online else "Offline",11,color=GREEN if online else MUTED,anchor="w").pack(anchor="w")
        def _click(c=comp):
            self.cli_selected=c; self._refresh_computers_ui(); self._refresh_devices_ui()
        def _bind_all(w):
            w.bind("<Button-1>",lambda e,c=comp: _click(c))
            for ch in w.winfo_children(): _bind_all(ch)
        _bind_all(frame)

    def _refresh_devices_ui(self):
        if not hasattr(self,"_cli_dev_scroll") or not self._cli_dev_scroll.winfo_exists(): return
        if not self.cli_selected:
            if getattr(self,"_last_devs_state",None)=="NONE": return
            self._last_devs_state="NONE"
            self._cli_srv_info.configure(text="Select a server",text_color=MUTED)
            self._cli_srv_badge.pack_forget()
            for w in self._cli_dev_scroll.winfo_children(): w.destroy()
            self._empty_state(self._cli_dev_scroll,"monitor","No server selected",
                              "Choose a server from the list to see its USB devices."); return

        comp=self.cli_selected; comp_id=comp.get("_id",""); online=self._is_online(comp)
        name=comp.get("name","Unknown"); devices=self.cli_dev_cache.get(comp_id,[])
        local_devs=getattr(self,"cli_local_devices",[])

        state_str = (str(online)+str(comp_id)+str(name)
                     +str(sorted([{"id":d.get("_id"),"name":d.get("name"),"cat":d.get("category"),"status":d.get("status"),"cmd":d.get("command_status"),"c":d.get("command"),
                                   "t":d.get("target_client_id"),"a":d.get("attached_client_id")} for d in devices],key=lambda x:str(x.get("id"))))
                     +str(sorted(self.cli_attached))+str(sorted((k,v.get("state")) for k,v in self._conn.items()))
                     +str(sorted([{"id":d.get("instance_id"),"status":d.get("status")} for d in local_devs],key=lambda x:str(x.get("id")))))

        def _header():
            self._cli_srv_info.configure(text=name,text_color=TEXT)
            ui_set_badge(self._cli_srv_badge,"Online" if online else "Offline","success" if online else "danger")
            self._cli_srv_badge.pack(side="left",padx=12)

        if getattr(self,"_last_devs_state",None)==state_str: _header(); return
        self._last_devs_state=state_str; _header()
        for w in self._cli_dev_scroll.winfo_children(): w.destroy()

        if not online:
            self._empty_state(self._cli_dev_scroll,"warning","Server is offline",
                              "Its devices will appear here when it reconnects."); return
        if not devices:
            self._empty_state(self._cli_dev_scroll,"usb","No USB devices on this server",
                              "Plug a USB device into the server PC."); return
        for dev in devices: self._make_device_card(dev,comp_id)

    def _make_device_card(self, dev, comp_id):
        bus_id=dev.get("bus_id",""); status=dev.get("status","available")
        cmd_status=dev.get("command_status","done"); name=dev.get("name","USB Device")
        vid_pid=dev.get("vid_pid",""); is_pending=(cmd_status=="pending")
        my_id=self._my_client_id; akey=f"{comp_id}:{bus_id}"
        attached_by=dev.get("attached_client_id","")
        reconnecting=(self._conn.get(akey,{}).get("state")=="reconnecting")
        mine=(akey in self.cli_attached) or (status=="in_use" and attached_by==my_id) or reconnecting
        connecting=(not mine) and dev.get("command")=="connect" and dev.get("target_client_id","")==my_id \
                   and cmd_status in ("pending","done")
        failed=(cmd_status=="error")
        busy_other=(status=="in_use") and not mine and not connecting and not failed \
                   and (attached_by or dev.get("target_client_id","")) != my_id
        who=attached_by or dev.get("target_client_id","")
        is_conn=mine; is_pending=is_pending or connecting

        if reconnecting:  badge,kind,border="Reconnecting","warning",YELLOW
        elif is_pending:  badge,kind,border="Processing","warning",YELLOW
        elif mine:        badge,kind,border="Connected","success",GREEN
        elif failed:      badge,kind,border="Failed","danger",RED
        elif busy_other:  badge,kind,border=(f"In use by {who[:12]}" if who else "In use"),"warning",None
        elif status=="shared": badge,kind,border="Shared","info",None
        else:             badge,kind,border="Available","neutral",None

        def _send(cmd): return lambda d=dev,c=comp_id: self._send_cmd(d,c,cmd)

        if busy_other:
            actions=[dict(text="In use",kind="secondary",disabled=True,cmd=lambda: None)]
        elif is_conn:
            actions=[dict(text="Disconnect",kind="danger",disabled=(is_pending and not reconnecting),
                          cmd=lambda: self._confirm("Disconnect device?",f"{name} will be detached from this PC.",
                                                    "Disconnect",_send("disconnect")))]
        else:
            actions=[dict(text="Connect",kind="success",icon="plug",disabled=is_pending,cmd=_send("connect"))]

        more=[]
        if not is_conn and not busy_other:
            if status=="shared": more.append(dict(text="Enable on server",kind="secondary",disabled=is_pending,cmd=_send("enable_on_server")))
            else:                more.append(dict(text="Disable on server",kind="warn",disabled=is_pending,cmd=_send("disable_on_server")))

        local_devs=getattr(self,"cli_local_devices",[])
        local_match=next((d for d in local_devs if d.get("manufacturer")==vid_pid),None)
        if local_match:
            is_local_enabled=("enabled" in local_match["status"].lower())
            def _toggle_local(en=not is_local_enabled,lid=local_match["instance_id"],n=name):
                def task():
                    toggle_local_device(lid,en); action="enabled" if en else "disabled"
                    msg=f"[{time.strftime('%H:%M:%S')}] Local device {action}: {n}"
                    self.cli_history.append(msg)
                    if hasattr(self,'_cli_hist_box') and self._cli_hist_box.winfo_exists():
                        self.after(0,lambda: self._append_box(self._cli_hist_box,msg))
                threading.Thread(target=task,daemon=True).start()
            if is_local_enabled:
                more.append(dict(text="Disable local copy",kind="danger",
                                 cmd=lambda: self._confirm("Disable local device?",
                                                           f"{name} will stop working on this PC until you enable it again.",
                                                           "Disable",_toggle_local)))
            else:
                more.append(dict(text="Enable local copy",kind="success",cmd=_toggle_local))

        cat = dev.get("category","")
        cli_sub = f"{cat}   •   Bus {bus_id}   •   {vid_pid}" if cat else f"Bus {bus_id}   •   {vid_pid}"
        self._build_device_card(self._cli_dev_scroll,name,cli_sub,
                                device_icon_name(f"{name} {cat}"),badge,kind,actions,more,border=border)

    def _send_cmd(self, dev, comp_id, cmd):
        dev_id=dev.get("_id"); bus_id=dev.get("bus_id"); akey=f"{comp_id}:{bus_id}"
        comp_obj = next((c for c in self.cli_computers if c.get("_id")==comp_id), {})
        host = self._pick_host(comp_obj) if comp_obj else ""
        clog = logging.getLogger("Client")
        name = dev.get("name","Device")
        my_id = self._my_client_id

        # If server uses VH engine, point VH client at the tunnel/LAN hub
        if cmd == "connect" and comp_obj.get("engine") == "virtualhere" and hasattr(self, 'vh_engine'):
            threading.Thread(
                target=self.vh_engine.connect_to_server,
                args=(comp_obj.get("tunnel_address",""), comp_obj.get("local_ip","")),
                daemon=True
            ).start()

        cli_db, cli_usb = self.cli_db, self.cli_usb
        dev["command"]=cmd; dev["command_status"]="pending"; self._refresh_devices_ui()

        def do_update():
            if cmd == "connect":
                # ✅ CLIENT-INITIATED CONNECT: Try to attach directly without waiting for server round-trip.
                # Server device must already be shared/bound. If not, server listener will bind first
                # and then the poll-loop will attach on next cycle.
                self._user_released.pop(akey, None); self._conn.pop(akey, None)
                if host and bus_id:
                    clog.info(f"🔌 Client-connect: attaching {name} via {host} ({comp_obj.get('engine', 'usbip')})")
                    ok = self._attach_for_comp(host, bus_id, comp_obj)
                    if ok:
                        self.cli_attached[akey] = host
                        self._conn[akey] = {"state": "ok", "since": time.time(), "fails": 0}
                        ts = time.strftime("%H:%M:%S")
                        entry = f"[{ts}] ✅ Connected: {name} ({bus_id})"
                        self.cli_history.append(entry)
                        if hasattr(self, '_cli_hist_box') and self._cli_hist_box.winfo_exists():
                            self._append_box(self._cli_hist_box, entry)
                        self.after(0, lambda: self.show_toast(f"USB attached: {name}", "success"))
                        # Update Firebase: command done, this PC now holds the device
                        try:
                            cli_db.update(f"computers/{comp_id}/usb_devices", dev_id, {
                                "command": "none", "command_status": "done",
                                "target_client_id": my_id, "attached_client_id": my_id,
                                "command_issued_at_ms": {".sv": "timestamp"}
                            })
                        except Exception: pass
                        self.after(0, self._refresh_devices_ui)
                        return
                    else:
                        # Direct attach failed — maybe device not yet bound on server.
                        # Fall back: write pending command so server binds first, then poll-loop attaches.
                        clog.warning(f"⚠️ Direct attach failed for {name} — sending bind request to server")
                        self.after(0, lambda: self.show_toast(f"Requesting server to share {name}…", "info", 3000))

                # Fallback: write pending so server listener processes bind
                payload = {"command": "connect", "command_status": "pending",
                           "target_client_id": my_id, "attached_client_id": "",
                           "command_issued_at_ms": {".sv": "timestamp"}}
                ok = cli_db.update(f"computers/{comp_id}/usb_devices", dev_id, payload)
                if not ok:
                    clog.error("Command error: could not reach Firebase")
                    self.after(0, lambda: self.show_toast("Command failed. Check network.", "error"))

            elif cmd == "disconnect":
                self._user_released[akey] = time.time(); self._conn.pop(akey, None)
                if bus_id and akey in self.cli_attached:
                    used = self.cli_attached.get(akey)
                    cli_usb.detach(bus_id, used if isinstance(used, str) else host)
                    self.cli_attached.pop(akey, None)
                    ts = time.strftime("%H:%M:%S")
                    entry = f"[{ts}] ⏏️  Disconnected: {name}"
                    self.cli_history.append(entry)
                    if hasattr(self, '_cli_hist_box') and self._cli_hist_box.winfo_exists():
                        self._append_box(self._cli_hist_box, entry)
                    clog.info(f"⏏️  Disconnected: {name}")
                payload = {"command": "disconnect", "command_status": "pending",
                           "target_client_id": my_id, "attached_client_id": ""}
                ok = cli_db.update(f"computers/{comp_id}/usb_devices", dev_id, payload)
                if not ok:
                    clog.error("Command error: could not reach Firebase")
                    self.after(0, lambda: self.show_toast("Command failed. Check network.", "error"))

            else:
                # Other commands (disable_on_server, enable_on_server)
                payload = {"command": cmd, "command_status": "pending"}
                cli_db.update(f"computers/{comp_id}/usb_devices", dev_id, payload)

        threading.Thread(target=do_update, daemon=True).start()

    # ══════════════════════════════════════════════════════════════════════════
    # LOCAL USB VIEW
    # ══════════════════════════════════════════════════════════════════════════
    def _render_local_usb_view(self):
        self._clear_content(); cf=self.content_frame
        _,side=self._page_header(cf,"Local USB devices","Physical USB devices connected to this PC.")
        ui_button(side,"Refresh","secondary",command=self._refresh_local_devices,icon="refresh",width=100,height=34).pack(side="right",padx=(0,10))
        self._local_dev_scroll=ui_scroll(cf); self._local_dev_scroll.pack(fill="both",expand=True,padx=28,pady=(0,20))
        self._refresh_local_devices()

    def _refresh_local_devices(self):
        if not hasattr(self,"_local_dev_scroll") or not self._local_dev_scroll.winfo_exists(): return
        def _bg():
            devices = get_local_devices()                   # usbipd subprocess: keep off the UI thread
            self.after(0, lambda: self._render_local_devices(devices))
        threading.Thread(target=_bg, daemon=True).start()

    def _render_local_devices(self,devices):
        if not hasattr(self,"_local_dev_scroll") or not self._local_dev_scroll.winfo_exists(): return
        for w in self._local_dev_scroll.winfo_children(): w.destroy()
        if not devices:
            self._empty_state(self._local_dev_scroll,"usb","No external USB devices","Plug in a device and press Refresh."); return
        for dev in devices: self._make_local_device_card(dev)

    def _make_local_device_card(self,dev):
        instance_id=dev.get("instance_id",""); desc=dev.get("description","USB Device")
        mfg=dev.get("manufacturer",""); is_enabled=("enabled" in dev.get("status","").lower())

        def _toggle(dev_id=instance_id,en=not is_enabled):
            def _task():
                toggle_local_device(dev_id,en); self.after(100,self._refresh_local_devices)
                self.after(0,lambda: self.show_toast(f"Device {'enabled' if en else 'disabled'}.","success"))
            threading.Thread(target=_task,daemon=True).start()

        if is_enabled:
            badge,kind,border="Enabled","success",None
            actions=[dict(text="Disable",kind="danger",
                          cmd=lambda: self._confirm("Disable device?",
                                                    f"{desc} will stop working on this PC until you enable it again.",
                                                    "Disable",_toggle))]
        else:
            badge,kind,border="Disabled","danger",RED
            actions=[dict(text="Enable",kind="success",cmd=_toggle)]

        self._build_device_card(self._local_dev_scroll,desc,f"{mfg}",device_icon_name(desc),badge,kind,actions,border=border)

    # ══════════════════════════════════════════════════════════════════════════
    # TOOLS VIEW
    # ══════════════════════════════════════════════════════════════════════════
    def _render_tools_view(self):
        self._clear_content(); cf=self.content_frame
        self._page_header(cf,"Tools","Diagnose and fix common USB-over-IP problems.")
        scroll=ui_scroll(cf); scroll.pack(fill="both",expand=True,padx=28,pady=(0,20))
        scroll.grid_columnconfigure(0,weight=1,uniform="tool")
        scroll.grid_columnconfigure(1,weight=1,uniform="tool")

        def _fix_vhci():
            self.show_toast("Running VHCI driver fix, please wait…","info",6000)
            def _task():
                try:
                    script=(
                        "powershell -NoProfile -ExecutionPolicy Bypass -Command \""
                        "$devices = Get-PnpDevice -Class USB | "
                        "Where-Object { $_.FriendlyName -match 'USBip 3.X' }; "
                        "foreach ($dev in $devices) { pnputil /remove-device $dev.InstanceId } ;"
                        "& 'C:\\Program Files\\USBip\\devnode.exe' install "
                        "'C:\\Program Files\\USBip\\usbip2_ude.inf'\"")
                    result=subprocess.run(script,shell=True,capture_output=True,text=True,timeout=60)
                    msg=("VHCI drivers fixed. Restart BhavyaUSBIP." if result.returncode==0 else "Fix needs Administrator rights.")
                    kind="success" if result.returncode==0 else "error"
                    self.after(0,lambda: self.show_toast(msg,kind,5000))
                except Exception as e: self.after(0,lambda: self.show_toast(f"Fix error: {e}","error",5000))
            threading.Thread(target=_task,daemon=True).start()

        def _detach_all():
            usb=self.cli_usb
            threading.Thread(target=lambda:(usb.detach_all(),self.after(0,lambda:self.show_toast("All attached devices detached.","success"))),daemon=True).start()

        def _unbind_all():
            usb=self.srv_usb
            threading.Thread(target=lambda:(usb.unbind_all(),self.after(0,lambda:self.show_toast("All server USB devices unbound.","success"))),daemon=True).start()

        def _check_tunnel():
            url=self.srv_tunnel_url
            if url: self.show_toast(f"Tunnel active: {url}","success",6000)
            else:   self.show_toast("No active tunnel. Running in LAN-only mode.","warning",5000)

        def _ping_test():
            self.show_toast("Running network diagnostics…","info",3000)
            def _task():
                results=[]
                # ✅ FIX: use correct port for each host
                for host,port in [("8.8.8.8",53),("firebase.google.com",443),("cloudflare.com",443)]:
                    try:
                        start=time.time()
                        socket.create_connection((host,port),timeout=5).close()
                        results.append(f"✅ {host}:{port}  ({int((time.time()-start)*1000)} ms)")
                    except Exception:
                        results.append(f"❌ {host}:{port}  (timeout)")
                self.after(0,lambda: self.show_toast("Network check complete. See Server > Live logs.","info",4000))
                logging.getLogger("Server").info("Network diagnostic:\n"+"\n".join(results))
            threading.Thread(target=_task,daemon=True).start()

        def _ask(title,msg,label,fn): return lambda: self._confirm(title,msg,label,fn)

        tools=[
            ("gear","Fix VHCI driver conflict",
             "Resolves 'Multiple instances of VHCI device interface found' by removing duplicate USB/IP host controllers and reinstalling a clean driver.",
             "Fix drivers","primary",_fix_vhci,"Needs admin"),
            ("logout","Detach all USB devices",
             "Force-detaches every remote USB device attached to this client. Use it if a device is stuck after disconnecting.",
             "Detach all","danger",
             _ask("Detach all devices?","Every remote device attached to this PC will be released.","Detach all",_detach_all),None),
            ("usb","Unbind all server devices",
             "Returns every USB device on this server to local Windows control. Use it if shared devices stay 'shared' after a restart.",
             "Unbind all","warn",
             _ask("Unbind all devices?","Sharing will stop for every USB device on this PC.","Unbind all",_unbind_all),None),
            ("globe","Check tunnel status",
             "Shows the Cloudflare tunnel address clients use to reach this server over the internet.",
             "Check tunnel","secondary",_check_tunnel,None),
            ("wireless","Network diagnostics",
             "Tests connectivity to Google DNS (8.8.8.8:53), Firebase and Cloudflare. Results are written to the Server live logs.",
             "Run test","secondary",_ping_test,None),
        ]
        for i,(icon,title,desc,btn_text,kind,fn,note) in enumerate(tools):
            card=ui_card(scroll); card.grid(row=i//2,column=i%2,sticky="nsew",padx=6,pady=6)
            top=ctk.CTkFrame(card,fg_color="transparent"); top.pack(fill="x",padx=18,pady=(18,0))
            ui_icon_tile(top,icon,size=40,icon_size=20).pack(side="left")
            if note: ui_badge(top,note,"warning").pack(side="right")
            ui_label(card,title,14,"bold",anchor="w").pack(anchor="w",padx=18,pady=(12,2))
            ui_label(card,desc,12,color=MUTED,anchor="w",justify="left",wraplength=290).pack(anchor="w",padx=18)
            ui_button(card,btn_text,kind,command=fn,height=36).pack(anchor="w",padx=18,pady=(14,18))

    # ══════════════════════════════════════════════════════════════════════════
    # ABOUT VIEW
    # ══════════════════════════════════════════════════════════════════════════
    def _render_about_view(self):
        self._clear_content(); cf=self.content_frame
        self._page_header(cf,"About","Version, system details and preferences.")
        scroll=ui_scroll(cf); scroll.pack(fill="both",expand=True,padx=28,pady=(0,20))

        app=ui_card(scroll); app.pack(fill="x",pady=6)
        arow=ctk.CTkFrame(app,fg_color="transparent"); arow.pack(fill="x",padx=20,pady=20)
        ctk.CTkLabel(arow,text="",image=ui_logo(56)).pack(side="left")
        acol=ctk.CTkFrame(arow,fg_color="transparent"); acol.pack(side="left",padx=16,fill="x",expand=True)
        ui_label(acol,APP_NAME,20,"bold",anchor="w").pack(anchor="w")
        ui_label(acol,f"Version {VERSION}   •   Developed by {DEVELOPER}",12,color=MUTED,anchor="w").pack(anchor="w",pady=(2,0))
        ui_label(acol,"Share any USB device across PCs over the internet using Cloudflare Tunnel and Firebase.",
                 12,color=MUTED,anchor="w",justify="left",wraplength=420).pack(anchor="w",pady=(6,0))
        btn_box=ctk.CTkFrame(arow,fg_color="transparent"); btn_box.pack(side="right")
        ui_button(btn_box,"Report Bug","secondary",icon="info",height=38,
                  command=lambda: os.startfile(GITHUB_ISSUES_URL)).pack(side="left",padx=(0,8))
        ui_button(btn_box,"Open dashboard","primary",icon="globe",height=38,
                  command=lambda: os.startfile(WEB_URL)).pack(side="left")

        sysc=ui_card(scroll); sysc.pack(fill="x",pady=6)
        ui_label(sysc,"System",14,"bold",anchor="w").pack(anchor="w",padx=20,pady=(16,8))
        for label,value in [("Computer Name",self.srv_comp_name),("Server ID",self.srv_comp_id),
                             ("Hostname",socket.gethostname()),("Local IP",self.srv_local_ip),
                             ("Windows",platform.version()[:50]),
                             ("Python",f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"),
                             ("Data folder",APP_DIR)]:
            row=ctk.CTkFrame(sysc,fg_color="transparent"); row.pack(fill="x",padx=20,pady=3)
            ui_label(row,label,12,color=MUTED,width=100,anchor="w").pack(side="left")
            ui_label(row,value,12,anchor="w",font=(MONO_FAMILY,12)).pack(side="left")
        ctk.CTkFrame(sysc,height=10,fg_color="transparent").pack()

        pref=ui_card(scroll); pref.pack(fill="x",pady=6)
        ui_label(pref,"Preferences",14,"bold",anchor="w").pack(anchor="w",padx=20,pady=(16,4))

        def _pref_row(title,subtitle,var,command):
            r=ctk.CTkFrame(pref,fg_color="transparent"); r.pack(fill="x",padx=20,pady=8)
            c=ctk.CTkFrame(r,fg_color="transparent"); c.pack(side="left",fill="x",expand=True)
            ui_label(c,title,13,anchor="w").pack(anchor="w")
            ui_label(c,subtitle,11,color=MUTED,anchor="w").pack(anchor="w")
            ctk.CTkSwitch(r,text="",variable=var,command=command,width=44,
                          button_color="white",progress_color=ACCENT_FILL,
                          fg_color=BORDER,button_hover_color="white").pack(side="right")

        self._auto_var=ctk.BooleanVar(value=is_autostart_enabled())
        _pref_row("Launch at Windows startup","Start BhavyaUSBIP in the tray when you sign in.",
                  self._auto_var,self._toggle_autostart)
        ui_divider(pref).pack(fill="x",padx=20)
        self._theme_var=ctk.BooleanVar(value=(self.current_theme=="Dark"))
        _pref_row("Dark theme","Switch between the dark and light appearance.",
                  self._theme_var,self._toggle_theme_from_switch)
        ctk.CTkFrame(pref,height=8,fg_color="transparent").pack()

        acc=ui_card(scroll); acc.pack(fill="x",pady=6)
        row=ctk.CTkFrame(acc,fg_color="transparent"); row.pack(fill="x",padx=20,pady=16)
        c=ctk.CTkFrame(row,fg_color="transparent"); c.pack(side="left",fill="x",expand=True)
        ui_label(c,"Account",14,"bold",anchor="w").pack(anchor="w")
        ui_label(c,self.shared_email or "Signed in",12,color=MUTED,anchor="w").pack(anchor="w")
        ui_button(row,"Sign out","danger",icon="logout",height=36,
                  command=lambda: self._confirm("Sign out?",
                                                "Attached devices will be released and sharing will stop.",
                                                "Sign out",self._logout)).pack(side="right")

        ui_label(scroll,f"© 2024 {DEVELOPER}  •  {APP_NAME} v{VERSION}  •  All rights reserved",
                 11,color=MUTED).pack(pady=(14,8))

    def _toggle_theme_from_switch(self):
        want_dark=self._theme_var.get()
        if want_dark != (self.current_theme=="Dark"): self._toggle_theme()

    def _toggle_autostart(self):
        if self._auto_var.get(): enable_autostart(); self.show_toast("Auto-start enabled.","success")
        else:                    disable_autostart(); self.show_toast("Auto-start disabled.","info")

    # ══════════════════════════════════════════════════════════════════════════
    # SERVICES & LOGOUT
    # ══════════════════════════════════════════════════════════════════════════
    def _stop_services(self, wait=False):
        self._gen += 1; self.srv_running=False; self.cli_running=False
        self.srv_auth.stop(); self.cli_auth.stop()
        srv_db,comp_id=self.srv_db,self.srv_comp_id
        tunnel,cli_usb,srv_usb=self.srv_tunnel,self.cli_usb,self.srv_usb
        cli_db,held,me=self.cli_db,list(self.cli_attached),self._my_client_id
        self.srv_db=None; self.cli_db=None
        self.srv_tunnel=CloudflareTunnel(); self.cli_usb=UsbipClient()
        self.srv_tunnel_url=""; self.cli_attached.clear(); self._conn.clear(); self._user_released.clear()
        self.cli_computers=[]; self.cli_dev_cache={}; self.cli_selected=None

        def _release_held():
            for key in held:                       # ask each server to unbind what we were holding
                comp,_,bus=key.partition(":")
                if cli_db and comp and bus:
                    cli_db.update(f"computers/{comp}/usb_devices",bus.replace("-","_").replace(".","_"),
                                  {"command":"disconnect","command_status":"pending",
                                   "target_client_id":me,"attached_client_id":""},retries=1)

        def _cleanup():
            try:
                if srv_db and comp_id:
                    srv_db.set("computers",comp_id,{"online":False,"tunnel_online":False,"last_seen":int(time.time())})
            except Exception: pass
            for fn in (tunnel.stop,cli_usb.detach_all,_release_held,srv_usb.unbind_all,self.bhavya_usb.stop_server):
                try: fn()
                except Exception: pass

        t=threading.Thread(target=_cleanup,daemon=True); t.start()
        if wait: t.join(timeout=15)
        return t

    def _logout(self):
        self._stop_services(); clear_session(); self.is_logged_in=False; self._show_login_screen()

    def _is_online(self, comp):
        if not comp.get("online",False): return False
        db=self.cli_db
        return is_fresh(comp,db.now() if db else time.time(),60)

    def _append_box(self, widget, text):
        def _do():
            try:
                widget.configure(state="normal"); widget.insert("end",text+"\n")
                widget.see("end"); widget.configure(state="disabled")
            except Exception: pass
        self.after(0,_do)

    def _force_logout_disabled(self):
        self._stop_services(); clear_session(); save_srv_cfg({}); save_cli_cfg({})
        self.is_logged_in=False; self._show_login_screen()
        def _msg():
            try: self._login_err.configure(text="Your account has been disabled by the administrator.")
            except Exception: pass
        self.after(500, _msg)


# ══════════════════════════════════════════════════════════════════════════════
# SINGLE INSTANCE GUARD
# ══════════════════════════════════════════════════════════════════════════════
_LOCK_PORT = 47832

def _acquire_single_instance():
    try:
        s=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,0)
        s.bind(("127.0.0.1",_LOCK_PORT)); s.listen(1); return s
    except OSError: return None

def _notify_existing_instance() -> bool:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(2)
        s.connect(("127.0.0.1", _LOCK_PORT))
        s.sendall(b"SHOW")
        s.close()
        return True
    except Exception:
        return False


# ══════════════════════════════════════════════════════════════════════════════
# SPLASH SCREEN
# ══════════════════════════════════════════════════════════════════════════════
class SplashScreen(ctk.CTkToplevel):
    def __init__(self, master):
        super().__init__(master)
        self.title(""); self.overrideredirect(True)
        self.attributes("-topmost",True); self.attributes("-alpha",0.0)
        self.configure(fg_color=PANEL); self.resizable(False,False)
        W,H=440,300; sw=self.winfo_screenwidth(); sh=self.winfo_screenheight()
        try: sc=float(self._get_window_scaling())
        except Exception: sc=1.0
        self.geometry(f"{W}x{H}+{max((sw-int(W*sc))//2,0)}+{max((sh-int(H*sc))//2,0)}")
        ctk.CTkLabel(self,text="",image=ui_logo(72)).pack(pady=(44,0))
        ui_label(self,APP_NAME,26,"bold").pack(pady=(14,0))
        ui_label(self,"USB over Internet",12,color=MUTED).pack(pady=(2,0))
        self._status_lbl=ui_label(self,"Starting…",12,color=MUTED); self._status_lbl.pack(pady=(26,0))
        self._bar=ctk.CTkProgressBar(self,width=300,height=4,mode="indeterminate",
                                     progress_color=ACCENT_FILL,fg_color=BORDER)
        self._bar.pack(pady=(10,0)); self._bar.start()
        ui_label(self,f"v{VERSION}   •   {DEVELOPER}",10,color=MUTED).pack(side="bottom",pady=14)
        self._fade(0.0,+1)

    def set_status(self,text:str):
        try: self._status_lbl.configure(text=text); self.update_idletasks()
        except Exception: pass

    def _fade(self,alpha:float,direction:int,callback=None):
        alpha=max(0.0,min(1.0,alpha+direction*0.07))
        try: self.attributes("-alpha",alpha)
        except Exception: pass
        if direction==1 and alpha<1.0:  self.after(18,lambda: self._fade(alpha,direction,callback))
        elif direction==-1 and alpha>0.0: self.after(14,lambda: self._fade(alpha,direction,callback))
        else:
            if callback: callback()

    def close_smoothly(self,callback=None):
        def _done():
            try: self.destroy()
            except Exception: pass
            if callback: callback()
        self._fade(1.0,-1,_done)


# ══════════════════════════════════════════════════════════════════════════════

# ══════════════════════════════════════════════════════════════════════════════
# AUTO-UPDATE  (Professional — auto download + silent install)
# ══════════════════════════════════════════════════════════════════════════════
UPDATE_CHECK_URL = "https://usbip-c0060-default-rtdb.firebaseio.com/latest_update.json"
_upd_log = logging.getLogger("AutoUpdate")


def _ver_tuple(v: str):
    """'5.2' -> (5, 2)"""
    try:
        return tuple(int(x) for x in str(v).strip().split("."))
    except Exception:
        return (0,)


def _check_for_update():
    """Returns update-info dict if a newer version is available, else None."""
    try:
        r = requests.get(UPDATE_CHECK_URL, timeout=8)
        if r.status_code == 200:
            data = r.json() or {}
            remote = str(data.get("version", "")).strip()
            if remote and _ver_tuple(remote) > _ver_tuple(VERSION):
                raw_url = data.get("download_url", "")
                # Convert Google Drive share link to direct download link
                gdrive_m = re.search(r"/d/([^/]+)/", raw_url)
                if gdrive_m:
                    raw_url = f"https://drive.google.com/uc?export=download&id={gdrive_m.group(1)}"
                return {
                    "version": remote,
                    "url": raw_url or WEB_URL,
                    "notes": data.get("notes", "A new version is available."),
                    "sha256": str(data.get("sha256", "")).strip().lower(),
                }
    except Exception as e:
        _upd_log.debug("Update check error: %s", e)
    return None


def _resolve_gdrive_url(url, sess):
    """Resolve a Google Drive share/uc link to an actual direct download URL.
    Handles large-file virus-scan confirmation pages automatically.
    """
    if "drive.google.com" not in url and "drive.usercontent.google.com" not in url:
        return url                          # Not a GDrive URL — return unchanged
    # Try the usercontent domain with confirm=t (works for public files)
    fid_m = re.search(r"[?&]id=([A-Za-z0-9_\-]+)", url)
    if not fid_m:
        fid_m = re.search(r"/d/([A-Za-z0-9_\-]+)", url)
    if fid_m:
        fid = fid_m.group(1)
        direct = (f"https://drive.usercontent.google.com/download"
                  f"?id={fid}&export=download&confirm=t&authuser=0")
        # HEAD to verify — if it's still HTML try fetching confirm token
        try:
            probe = sess.get(direct, stream=True, timeout=20)
            ct = probe.headers.get("content-type", "")
            if "text/html" not in ct:
                probe.close()
                return direct               # Looks like a real file!
            # Parse confirm token from response HTML
            html = probe.content
            probe.close()
            m = re.search(rb'name="confirm"\s+value="([^"]+)"', html)
            if not m:
                m = re.search(rb'confirm=([0-9A-Za-z_\-]+)', html)
            if m:
                token = m.group(1).decode("utf-8", "replace")
                return (f"https://drive.usercontent.google.com/download"
                        f"?id={fid}&export=download&confirm={token}&authuser=0")
        except Exception as e:
            _upd_log.warning("GDrive probe failed: %s", e)
        return direct                       # Best effort
    return url


def _download_update_with_progress(url, dest, on_progress=None, on_done=None, on_error=None, expected_sha256=""):
    """Download url to dest in a background thread.
    Handles Google Drive share links including large-file confirmation pages.
    on_progress(pct: int) 0-100, on_done(path), on_error(msg)
    """
    def _worker():
        tmp = dest + ".part"
        sess = requests.Session()
        sess.headers.update({"User-Agent": f"BhavyaUSBIP/{VERSION}"})
        try:
            _upd_log.info("Downloading update from %s", url)
            actual_url = _resolve_gdrive_url(url, sess)
            _upd_log.info("Resolved URL: %s", actual_url[:100])
            resp = sess.get(actual_url, stream=True, timeout=180)
            resp.raise_for_status()
            total = int(resp.headers.get("content-length", 0))
            done = 0
            with open(tmp, "wb") as f:
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    f.write(chunk)
                    done += len(chunk)
                    if on_progress:
                        if total:
                            on_progress(min(int(done * 100 / total), 99))
                        else:
                            # No content-length: pulse up to 95
                            on_progress(min(95, int(done / 1048576)))
            fsize = os.path.getsize(tmp)
            _upd_log.info("Downloaded %d bytes to %s", fsize, tmp)
            # Validate: installer must be at least 5 MB and start with MZ
            with open(tmp, "rb") as f:
                magic = f.read(2)
            if magic != b"MZ":
                raise IOError(
                    f"Downloaded file is not a valid Windows executable "
                    f"({fsize} bytes, header={magic.hex()}). "
                    "Make sure the Google Drive file is shared as 'Anyone with the link'."
                )
            if fsize < 5 * 1024 * 1024:
                raise IOError(
                    f"Downloaded file is too small ({fsize // 1024} KB). "
                    "The installer may not have downloaded completely."
                )
            exp = (expected_sha256 or "").strip().lower()
            if len(exp) == 64:
                h = hashlib.sha256()
                with open(tmp, "rb") as f:
                    for block in iter(lambda: f.read(1048576), b""):
                        h.update(block)
                got = h.hexdigest().lower()
                if got != exp:
                    raise IOError(
                        f"Installer SHA-256 verification failed "
                        f"(expected {exp[:12]}..., got {got[:12]}...)."
                    )
                _upd_log.info("Update SHA-256 verified: %s", got[:16])
            os.replace(tmp, dest)
            _upd_log.info("Update saved: %s (%d MB)", dest, os.path.getsize(dest) // 1048576)
            if on_progress:
                on_progress(100)
            if on_done:
                on_done(dest)
        except Exception as e:
            _upd_log.error("Download failed: %s", e)
            try:
                os.remove(tmp)
            except OSError:
                pass
            if on_error:
                on_error(str(e))
    threading.Thread(target=_worker, daemon=True).start()


def _launch_installer_and_exit(setup_path, app):
    """Run the Inno Setup installer silently then quit this app so installer can replace files."""
    try:
        _upd_log.info("Launching installer: %s", setup_path)
        subprocess.Popen(
            [setup_path, "/VERYSILENT", "/SP-", "/SUPPRESSMSGBOXES",
             "/NORESTART", "/CLOSEAPPLICATIONS"],
            creationflags=NO_WINDOW,
        )
    except Exception as e:
        _upd_log.error("Failed to launch installer: %s", e)
        import webbrowser
        webbrowser.open(WEB_URL)
        return
    app.after(1500, app._quit_app)


def _show_update_dialog(app, info: dict):
    """Professional update dialog with progress bar, auto-download and auto-install."""
    dlg = ctk.CTkToplevel(app)
    dlg.title("Update Available")
    dlg.resizable(False, False)
    dlg.attributes("-topmost", True)
    dlg.configure(fg_color=PANEL)
    W2, H2 = 500, 320
    app._place_dialog(dlg, W2, H2)

    def _grab():
        try:
            if dlg.winfo_exists():
                dlg.grab_set()
        except Exception:
            pass
    dlg.after(150, _grab)

    # 1. Buttons at bottom (always visible)
    row = ctk.CTkFrame(dlg, fg_color="transparent")
    row.pack(side="bottom", fill="x", padx=26, pady=(0, 20))
    later_btn  = ui_button(row, "Later", "secondary",
                           command=dlg.destroy, width=90, height=38)
    later_btn.pack(side="right", padx=(0, 8))
    update_btn = ui_button(row, "Update Now", "primary", width=160, height=38)
    update_btn.pack(side="right")

    # 2. Progress bar area above buttons
    prog_frame = ctk.CTkFrame(dlg, fg_color="transparent")
    prog_frame.pack(side="bottom", fill="x", padx=26, pady=(0, 10))
    prog_bar  = ctk.CTkProgressBar(prog_frame, height=8, corner_radius=4)
    prog_bar.set(0)
    status_lbl = ui_label(prog_frame, "", 11, color=MUTED, anchor="w")

    # 3. Header & Notes (top area)
    body = ctk.CTkFrame(dlg, fg_color="transparent")
    body.pack(side="top", fill="both", expand=True, padx=26, pady=(24, 10))
    ui_icon_tile(body, "info", size=44, icon_size=22,
                 color=ACCENT, bg=ACCENT_SOFT).pack(side="left", anchor="n")
    txt = ctk.CTkFrame(body, fg_color="transparent")
    txt.pack(side="left", fill="both", expand=True, padx=(16, 0))
    ui_label(txt, "Update Available", 17, "bold", anchor="w").pack(anchor="w")
    ui_label(txt, f"Version {info['version']}  (installed: {VERSION})",
             12, color=MUTED, anchor="w").pack(anchor="w", pady=(2, 6))
    ui_label(txt, info.get("notes", ""), 12, anchor="w",
             justify="left", wraplength=330).pack(anchor="w")

    _state = {"downloading": False, "dest": ""}

    def _safe(fn):
        """Run fn on main thread only if dialog still exists."""
        def wrapper():
            try:
                if dlg.winfo_exists():
                    fn()
            except Exception:
                pass
        dlg.after(0, wrapper)

    def _on_progress(pct):
        def _set():
            prog_bar.set(pct / 100)
            status_lbl.configure(text=f"Downloading…  {pct}%")
        _safe(_set)

    def _on_done(path):
        _state["dest"] = path
        def _ready():
            prog_bar.set(1.0)
            status_lbl.configure(text="Download complete — ready to install!")
            update_btn.configure(text="Install Now", state="normal",
                                 command=lambda: _install(_state["dest"]))
            later_btn.configure(state="normal")
        _safe(_ready)

    def _on_error(msg):
        def _err():
            status_lbl.configure(text=f"Error: {msg[:65]}")
            prog_bar.configure(progress_color="#EF4444")
            update_btn.configure(text="Retry", state="normal")
            later_btn.configure(state="normal")
        _safe(_err)
        _state["downloading"] = False

    def _install(path):
        def _do():
            status_lbl.configure(text="Launching installer…")
            update_btn.configure(state="disabled")
            later_btn.configure(state="disabled")
        _safe(_do)
        dlg.after(600, lambda: _launch_installer_and_exit(path, app))

    def _start_download():
        if _state["downloading"]:
            return
        _state["downloading"] = True
        update_btn.configure(state="disabled", text="Downloading…")
        later_btn.configure(state="disabled")
        prog_bar.pack(fill="x", pady=(6, 0))
        status_lbl.pack(anchor="w", pady=(2, 0))
        dlg.update_idletasks()
        dest = os.path.join(APP_DIR, f"BhavyaUSBIP_Setup_v{info['version']}.exe")
        _download_update_with_progress(
            info["url"], dest,
            on_progress=_on_progress,
            on_done=_on_done,
            on_error=_on_error,
            expected_sha256=info.get("sha256", ""),
        )

    update_btn.configure(command=_start_download)


# ══════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ══════════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")

    lock_sock = _acquire_single_instance()
    if lock_sock is None:
        # If running instance is alive and received SHOW, exit silently without intrusive modal popup
        if not _notify_existing_instance():
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                0,
                (f"{APP_NAME} is already running in background.\n\n"
                 "Look for the BhavyaUSBIP icon in the system tray near the clock."),
                f"{APP_NAME} - Already Running",
                0x00000040 | 0x00010000  # MB_OK | MB_SETFOREGROUND
            )
        sys.exit(0)

    START_HIDDEN = "--tray" in sys.argv          # Windows autostart: run silently in the tray
    app = BhavyaApp()
    app.withdraw()
    splash = SplashScreen(app)
    if START_HIDDEN: splash.withdraw()
    try:
        if is_autostart_enabled(): enable_autostart()      # upgrade an older entry to start in the tray
    except Exception: pass
    app.update()

    _upd_result = [None]

    splash.set_status("Checking for updates…")     # set here: Tk must not be touched from a thread before mainloop starts
    def _bg_update():
        _upd_result[0] = _check_for_update()

    upd_thread = threading.Thread(target=_bg_update, daemon=True)
    upd_thread.start()

    def _listen_for_show():
        while True:
            try:
                conn,_ = lock_sock.accept(); msg=conn.recv(16); conn.close()
                if msg == b"SHOW": app.after(0, app._show_from_tray)
            except Exception: break
    threading.Thread(target=_listen_for_show, daemon=True).start()

    app.after(0, lambda: splash.set_status("Initialising…"))
    app.update()

    def _wait_for_update_and_start():
        if upd_thread.is_alive():
            app.after(100, _wait_for_update_and_start); return
        splash.set_status("Ready!")
        app.after(350, _start_fade)

    def _start_fade():
        splash.close_smoothly(callback=_on_splash_closed)

    def _on_splash_closed():
        if START_HIDDEN: return
        app._center_window()
        app.attributes("-alpha", 0.0); app.deiconify(); app.lift()
        def _fade_main(a=0.0):
            a=min(a+0.07,1.0)
            try: app.attributes("-alpha",a)
            except Exception: pass
            if a<1.0: app.after(16,lambda: _fade_main(a))
            else:
                if _upd_result[0]: app.after(1200,lambda: _show_update_dialog(app,_upd_result[0]))
        app.after(0,_fade_main)

    app.after(100, _wait_for_update_and_start)
    app.mainloop()
