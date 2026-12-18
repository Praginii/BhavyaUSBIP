"""
BhavyaWire Custom USB-over-IP Engine (v1.0)
===========================================
100% open-source, commercial-friendly architecture built on:
  - Server Capture : daynix/UsbDk (Apache 2.0) via libusb-1.0.dll (LGPL/dynamic)
  - Transport      : BhavyaWire binary protocol (TCP + zlib compression + heartbeat + fast recovery)
  - Client Virtual : Local USB/IP loopback bridge -> WHQL-attested usbip2_ude.sys (BSD-2-Clause)

Zero driver-replacement needed on the Server PC (UsbDk hooks cleanly and restores on disconnect).
"""

from __future__ import annotations

import ctypes as ct
import hmac
import json
import logging
import os
import queue
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor

_log = logging.getLogger("BhavyaWire")

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0

BHAVYAWIRE_PORT = 3245
BHAVYAWIRE_MAGIC = b"BW"

# ── BhavyaWire Binary Frame Types ─────────────────────────────────────────────
BW_DEVLIST_REQ   = 0x01
BW_DEVLIST_RESP  = 0x02
BW_IMPORT_REQ    = 0x03
BW_IMPORT_RESP   = 0x04
BW_URB_SUBMIT    = 0x05
BW_URB_RET       = 0x06
BW_URB_UNLINK    = 0x07
BW_URB_UNLINK_RET = 0x08
BW_PING          = 0x09
BW_PONG          = 0x0A
BW_DETACH        = 0x0B
BW_REV_REGISTER    = 0x0C
BW_REV_REG_ACK     = 0x0D
BW_REV_CONNECT     = 0x0E
BW_REV_CONNECT_ACK = 0x0F
BW_REV_OPEN        = 0x10
BW_REV_DATA        = 0x11
BW_REV_CLOSE       = 0x12

BW_FLAG_ZLIB     = 0x01
_BW_HDR_STRUCT   = struct.Struct(">2sBB I")   # magic(2), msg_type(1), flags(1), length(4)

# ── USB/IP v1.1.1 Wire Constants ──────────────────────────────────────────────
USBIP_VERSION    = 0x0111
OP_REQ_DEVLIST   = 0x8005
OP_REP_DEVLIST   = 0x0005
OP_REQ_IMPORT    = 0x8003
OP_REP_IMPORT    = 0x0003
USBIP_CMD_SUBMIT = 0x00000001
USBIP_CMD_UNLINK = 0x00000002
USBIP_RET_SUBMIT = 0x00000003
USBIP_RET_UNLINK = 0x00000004

_OP_HDR          = struct.Struct(">HHI")
_USBIP_BASIC     = struct.Struct(">IIIII")
_USBIP_CMD_SUB   = struct.Struct(">Iiiii8s")   # 28 bytes (20 basic + 28 = 48 total)
_USBIP_RET_SUB   = struct.Struct(">iiiii8s")   # 28 bytes (20 basic + 28 = 48 total)
_USBIP_ISO_DESC  = struct.Struct(">IIII")
_USBIP_DEV_HEAD  = struct.Struct(">256s32sIIIHHHBBBBBB")  # 312 bytes

# libusb -> USB/IP speed enum mapping (note: libusb 4=SUPER -> Linux USB_SPEED_SUPER=5)
_LIBUSB_TO_USBIP_SPEED = {0: 0, 1: 1, 2: 2, 3: 3, 4: 5, 5: 6}

# libusb error -> Linux negative -errno for usbip2_ude.sys
_LIBUSB_ERR_TO_ERRNO = {
    0: 0,
    -1: -5,      # IO -> -EIO
    -2: -22,     # INVALID_PARAM -> -EINVAL
    -3: -13,     # ACCESS -> -EACCES
    -4: -19,     # NO_DEVICE -> -ENODEV
    -5: -2,      # NOT_FOUND -> -ENOENT
    -6: -16,     # BUSY -> -EBUSY
    -7: -110,    # TIMEOUT -> -ETIMEDOUT
    -8: -75,     # OVERFLOW -> -EOVERFLOW
    -9: -32,     # PIPE / STALL -> -EPIPE
    -10: -4,     # INTERRUPTED -> -EINTR
    -11: -12,    # NO_MEM -> -ENOMEM
    -12: -95,    # NOT_SUPPORTED -> -EOPNOTSUPP
}

# libusb_transfer_status -> Linux -errno
_XFER_STATUS_TO_ERRNO = {
    0: 0,        # COMPLETED
    1: -5,       # ERROR -> -EIO
    2: -110,     # TIMED_OUT -> -ETIMEDOUT
    3: -104,     # CANCELLED -> -ECONNRESET
    4: -32,      # STALL -> -EPIPE
    5: -19,      # NO_DEVICE -> -ENODEV
    6: -75,      # OVERFLOW -> -EOVERFLOW
}


# ══════════════════════════════════════════════════════════════════════════════
# UsbDk & libusb-1.0.dll Discovery & Setup Helpers
# ══════════════════════════════════════════════════════════════════════════════
def get_usbdk_msi_path() -> str:
    """Locate bundled UsbDk_x64.msi installer (verified non-truncated > 1 MB)."""
    candidates = []
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(sys.executable)
        candidates.extend([
            os.path.join(exe_dir, "prereqs", "UsbDk_x64.msi"),
            os.path.join(exe_dir, "_internal", "prereqs", "UsbDk_x64.msi"),
            os.path.join(exe_dir, "UsbDk_x64.msi"),
        ])
    if hasattr(sys, "_MEIPASS"):
        candidates.append(os.path.join(sys._MEIPASS, "prereqs", "UsbDk_x64.msi"))
        candidates.append(os.path.join(sys._MEIPASS, "UsbDk_x64.msi"))
    base_dir = os.path.dirname(os.path.abspath(__file__))
    candidates.extend([
        os.path.join(base_dir, "prereqs", "UsbDk_x64.msi"),
        os.path.join(base_dir, "UsbDk_x64.msi"),
        r"C:\Program Files\BhavyaUSBIP\prereqs\UsbDk_x64.msi",
    ])
    for p in candidates:
        if os.path.isfile(p) and os.path.getsize(p) > 1_000_000:
            return p
    return ""


def is_usbdk_installed() -> bool:
    """Return True if daynix UsbDk runtime driver/service is installed on this Windows PC."""
    if os.name != "nt":
        return False
    for p in (
        r"C:\Program Files\UsbDk Runtime Library\UsbDkController.exe",
        r"C:\Program Files (x86)\UsbDk Runtime Library\UsbDkController.exe",
        r"C:\Windows\System32\drivers\UsbDk.sys",
    ):
        if os.path.isfile(p):
            return True
    try:
        r = subprocess.run(
            ["sc", "query", "UsbDk"],
            capture_output=True, text=True, timeout=4, creationflags=NO_WINDOW
        )
        if r.returncode == 0 and "UsbDk" in r.stdout:
            return True
    except Exception:
        pass
    return False


def is_usbdk_operational() -> bool:
    """Return True only when UsbDk.sys filter is actively attached to USB controllers
    (false if not installed or if a one-time PC reboot is pending after MSI install)."""
    if not is_usbdk_installed():
        return False
    helper_candidates = [
        r"C:\Program Files\UsbDk Runtime Library\UsbDkHelper.dll",
        r"C:\Program Files (x86)\UsbDk Runtime Library\UsbDkHelper.dll",
    ]
    helper_path = next((p for p in helper_candidates if os.path.isfile(p)), "")
    if not helper_path:
        return False
    try:
        hd = ct.WinDLL(helper_path)
        hd.UsbDk_GetDevicesList.argtypes = [ct.POINTER(ct.c_void_p), ct.POINTER(ct.c_ulong)]
        hd.UsbDk_GetDevicesList.restype = ct.c_int
        hd.UsbDk_ReleaseDevicesList.argtypes = [ct.c_void_p]
        hd.UsbDk_ReleaseDevicesList.restype = None
        arr = ct.c_void_p()
        cnt = ct.c_ulong(0)
        ok = hd.UsbDk_GetDevicesList(ct.byref(arr), ct.byref(cnt))
        if arr:
            try:
                hd.UsbDk_ReleaseDevicesList(arr)
            except Exception:
                pass
        return bool(ok)
    except Exception:
        return False


_LAST_USBDK_ERR = ""


def install_usbdk_driver() -> bool:
    """Silently install bundled UsbDk_x64.msi (or download full MSI if bundled copy is missing)."""
    global _LAST_USBDK_ERR
    _LAST_USBDK_ERR = ""
    if is_usbdk_installed():
        return True
    msi = get_usbdk_msi_path()
    if not msi:
        # Fallback: download verified full MSI from official daynix/UsbDk release
        try:
            import urllib.request
            app_dir = os.path.join(os.getenv("LOCALAPPDATA", os.path.expanduser("~")), "BhavyaUSBIP")
            os.makedirs(app_dir, exist_ok=True)
            dl_msi = os.path.join(app_dir, "UsbDk_x64.msi")
            tmp_msi = dl_msi + ".tmp"
            url = "https://github.com/daynix/UsbDk/releases/download/v1.00-22/UsbDk_1.0.22_x64.msi"
            _log.info("Downloading full UsbDk_x64.msi...")
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "BhavyaUSBIP"}), timeout=120) as resp:
                with open(tmp_msi, "wb") as fh:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        fh.write(chunk)
            if os.path.getsize(tmp_msi) > 1_000_000:
                os.replace(tmp_msi, dl_msi)
                msi = dl_msi
        except Exception as e:
            _LAST_USBDK_ERR = f"UsbDk MSI missing & download failed: {e}"
            _log.error(_LAST_USBDK_ERR)
            return False
    if not msi:
        _LAST_USBDK_ERR = "UsbDk_x64.msi missing or incomplete."
        _log.error(_LAST_USBDK_ERR)
        return False
    try:
        _log.info(f"Installing UsbDk driver from {msi}...")
        r = subprocess.run(
            ["msiexec.exe", "/i", msi, "/qn", "/norestart"],
            capture_output=True, text=True, timeout=120, creationflags=NO_WINDOW
        )
        if r.returncode in (0, 3010):
            _log.info("✅ UsbDk driver installed successfully.")
            return True
        if r.returncode in (1603, 1925):
            # Retry with explicit UAC prompt if current process wasn't elevated
            _log.warning(f"msiexec returned {r.returncode}; retrying elevated...")
            ps = f"Start-Process msiexec.exe -ArgumentList '/i \"{msi}\" /qn /norestart' -Verb RunAs -Wait"
            r2 = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=120, creationflags=NO_WINDOW)
            if is_usbdk_installed():
                _log.info("✅ UsbDk driver installed (elevated).")
                return True
            _LAST_USBDK_ERR = f"Admin permission needed (code {r.returncode}/{r2.returncode})"
        else:
            _LAST_USBDK_ERR = f"msiexec failed (code {r.returncode})"
        _log.error(f"UsbDk install failed ({_LAST_USBDK_ERR}): {r.stderr or r.stdout}")
        return False
    except Exception as e:
        _LAST_USBDK_ERR = str(e)
        _log.error(f"UsbDk install exception: {e}")
        return False


def get_last_usbdk_error() -> str:
    return _LAST_USBDK_ERR


def get_libusb_dll_path() -> str:
    """Locate 64-bit libusb-1.0.dll without requiring heavy external Python packages."""
    candidates = []
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(sys.executable)
        candidates.extend([
            os.path.join(exe_dir, "libusb-1.0.dll"),
            os.path.join(exe_dir, "_internal", "libusb-1.0.dll"),
            os.path.join(exe_dir, "prereqs", "libusb-1.0.dll"),
        ])
    if hasattr(sys, "_MEIPASS"):
        candidates.append(os.path.join(sys._MEIPASS, "libusb-1.0.dll"))
    base_dir = os.path.dirname(os.path.abspath(__file__))
    candidates.extend([
        os.path.join(base_dir, "prereqs", "libusb-1.0.dll"),
        os.path.join(base_dir, "libusb-1.0.dll"),
        r"C:\Program Files\BhavyaUSBIP\libusb-1.0.dll",
        r"C:\Program Files\BhavyaUSBIP\prereqs\libusb-1.0.dll",
    ])
    for p in candidates:
        if os.path.isfile(p):
            return p
    # Fallback: check site-packages `libusb` wheel if present
    try:
        import libusb as _pkg
        pkg_dir = os.path.dirname(_pkg.__file__)
        for arch in ("x86_64", "x64", "amd64"):
            p = os.path.join(pkg_dir, "_platform", "windows", arch, "libusb-1.0.dll")
            if os.path.isfile(p):
                return p
    except Exception:
        pass
    return shutil.which("libusb-1.0.dll") or ""


# ══════════════════════════════════════════════════════════════════════════════
# Minimal Verified ctypes Bindings for libusb-1.0.30 (64-bit Windows)
# ══════════════════════════════════════════════════════════════════════════════
class _Timeval(ct.Structure):
    _fields_ = [("tv_sec", ct.c_long), ("tv_usec", ct.c_long)]


class _DeviceDescriptor(ct.Structure):
    _fields_ = [
        ("bLength", ct.c_ubyte),
        ("bDescriptorType", ct.c_ubyte),
        ("bcdUSB", ct.c_ushort),
        ("bDeviceClass", ct.c_ubyte),
        ("bDeviceSubClass", ct.c_ubyte),
        ("bDeviceProtocol", ct.c_ubyte),
        ("bMaxPacketSize0", ct.c_ubyte),
        ("idVendor", ct.c_ushort),
        ("idProduct", ct.c_ushort),
        ("bcdDevice", ct.c_ushort),
        ("iManufacturer", ct.c_ubyte),
        ("iProduct", ct.c_ubyte),
        ("iSerialNumber", ct.c_ubyte),
        ("bNumConfigurations", ct.c_ubyte),
    ]


class _EndpointDescriptor(ct.Structure):
    _fields_ = [
        ("bLength", ct.c_ubyte),
        ("bDescriptorType", ct.c_ubyte),
        ("bEndpointAddress", ct.c_ubyte),
        ("bmAttributes", ct.c_ubyte),
        ("wMaxPacketSize", ct.c_ushort),
        ("bInterval", ct.c_ubyte),
        ("bRefresh", ct.c_ubyte),
        ("bSynchAddress", ct.c_ubyte),
        ("extra", ct.POINTER(ct.c_ubyte)),
        ("extra_length", ct.c_long),
    ]


class _InterfaceDescriptor(ct.Structure):
    _fields_ = [
        ("bLength", ct.c_ubyte),
        ("bDescriptorType", ct.c_ubyte),
        ("bInterfaceNumber", ct.c_ubyte),
        ("bAlternateSetting", ct.c_ubyte),
        ("bNumEndpoints", ct.c_ubyte),
        ("bInterfaceClass", ct.c_ubyte),
        ("bInterfaceSubClass", ct.c_ubyte),
        ("bInterfaceProtocol", ct.c_ubyte),
        ("iInterface", ct.c_ubyte),
        ("endpoint", ct.POINTER(_EndpointDescriptor)),
        ("extra", ct.POINTER(ct.c_ubyte)),
        ("extra_length", ct.c_long),
    ]


class _Interface(ct.Structure):
    _fields_ = [
        ("altsetting", ct.POINTER(_InterfaceDescriptor)),
        ("num_altsetting", ct.c_long),
    ]


class _ConfigDescriptor(ct.Structure):
    _fields_ = [
        ("bLength", ct.c_ubyte),
        ("bDescriptorType", ct.c_ubyte),
        ("wTotalLength", ct.c_ushort),
        ("bNumInterfaces", ct.c_ubyte),
        ("bConfigurationValue", ct.c_ubyte),
        ("iConfiguration", ct.c_ubyte),
        ("bmAttributes", ct.c_ubyte),
        ("MaxPower", ct.c_ubyte),
        ("interface", ct.POINTER(_Interface)),
        ("extra", ct.POINTER(ct.c_ubyte)),
        ("extra_length", ct.c_long),
    ]


class _IsoPacketDescriptor(ct.Structure):
    _fields_ = [
        ("length", ct.c_ulong),
        ("actual_length", ct.c_ulong),
        ("status", ct.c_long),
    ]


class _Transfer(ct.Structure):
    pass


_XFER_CB = ct.WINFUNCTYPE(None, ct.POINTER(_Transfer)) if os.name == "nt" else ct.CFUNCTYPE(None, ct.POINTER(_Transfer))

_Transfer._fields_ = [
    ("dev_handle", ct.c_void_p),
    ("flags", ct.c_ubyte),
    ("endpoint", ct.c_ubyte),
    ("type", ct.c_ubyte),
    ("timeout", ct.c_ulong),
    ("status", ct.c_long),
    ("length", ct.c_long),
    ("actual_length", ct.c_long),
    ("callback", _XFER_CB),
    ("user_data", ct.c_void_p),
    ("buffer", ct.POINTER(ct.c_ubyte)),
    ("num_iso_packets", ct.c_long),
    ("iso_packet_desc", _IsoPacketDescriptor * 0),
]


class _InitOption(ct.Structure):
    _fields_ = [("option", ct.c_long), ("value", ct.c_int64)]


class _LibUsbApi:
    """Thin, thread-safe ctypes loader around libusb-1.0.dll."""

    def __init__(self, dll_path: str):
        self.dll_path = dll_path
        # Use WinDLL on Windows (same x64 calling convention, handles WINAPI stdcall cleanly)
        loader = ct.WinDLL if os.name == "nt" else ct.CDLL
        self.lib = loader(dll_path)
        self._bind()

    def _bind(self):
        L = self.lib
        L.libusb_init.argtypes = [ct.POINTER(ct.c_void_p)]
        L.libusb_init.restype = ct.c_int

        if hasattr(L, "libusb_init_context"):
            L.libusb_init_context.argtypes = [ct.POINTER(ct.c_void_p), ct.POINTER(_InitOption), ct.c_int]
            L.libusb_init_context.restype = ct.c_int

        L.libusb_exit.argtypes = [ct.c_void_p]
        L.libusb_exit.restype = None

        L.libusb_set_option.argtypes = [ct.c_void_p, ct.c_int]
        L.libusb_set_option.restype = ct.c_int

        L.libusb_get_device_list.argtypes = [ct.c_void_p, ct.POINTER(ct.POINTER(ct.c_void_p))]
        L.libusb_get_device_list.restype = ct.c_ssize_t

        L.libusb_free_device_list.argtypes = [ct.POINTER(ct.c_void_p), ct.c_int]
        L.libusb_free_device_list.restype = None

        L.libusb_ref_device.argtypes = [ct.c_void_p]
        L.libusb_ref_device.restype = ct.c_void_p

        L.libusb_unref_device.argtypes = [ct.c_void_p]
        L.libusb_unref_device.restype = None

        L.libusb_get_bus_number.argtypes = [ct.c_void_p]
        L.libusb_get_bus_number.restype = ct.c_ubyte

        L.libusb_get_device_address.argtypes = [ct.c_void_p]
        L.libusb_get_device_address.restype = ct.c_ubyte

        L.libusb_get_port_numbers.argtypes = [ct.c_void_p, ct.POINTER(ct.c_ubyte), ct.c_int]
        L.libusb_get_port_numbers.restype = ct.c_int

        L.libusb_get_device_speed.argtypes = [ct.c_void_p]
        L.libusb_get_device_speed.restype = ct.c_int

        L.libusb_get_device_descriptor.argtypes = [ct.c_void_p, ct.POINTER(_DeviceDescriptor)]
        L.libusb_get_device_descriptor.restype = ct.c_int

        L.libusb_get_active_config_descriptor.argtypes = [ct.c_void_p, ct.POINTER(ct.POINTER(_ConfigDescriptor))]
        L.libusb_get_active_config_descriptor.restype = ct.c_int

        L.libusb_get_config_descriptor.argtypes = [ct.c_void_p, ct.c_ubyte, ct.POINTER(ct.POINTER(_ConfigDescriptor))]
        L.libusb_get_config_descriptor.restype = ct.c_int

        L.libusb_free_config_descriptor.argtypes = [ct.POINTER(_ConfigDescriptor)]
        L.libusb_free_config_descriptor.restype = None

        L.libusb_open.argtypes = [ct.c_void_p, ct.POINTER(ct.c_void_p)]
        L.libusb_open.restype = ct.c_int

        L.libusb_close.argtypes = [ct.c_void_p]
        L.libusb_close.restype = None

        L.libusb_get_string_descriptor_ascii.argtypes = [ct.c_void_p, ct.c_ubyte, ct.POINTER(ct.c_ubyte), ct.c_int]
        L.libusb_get_string_descriptor_ascii.restype = ct.c_int

        L.libusb_set_configuration.argtypes = [ct.c_void_p, ct.c_int]
        L.libusb_set_configuration.restype = ct.c_int

        L.libusb_claim_interface.argtypes = [ct.c_void_p, ct.c_int]
        L.libusb_claim_interface.restype = ct.c_int

        L.libusb_release_interface.argtypes = [ct.c_void_p, ct.c_int]
        L.libusb_release_interface.restype = ct.c_int

        L.libusb_set_interface_alt_setting.argtypes = [ct.c_void_p, ct.c_int, ct.c_int]
        L.libusb_set_interface_alt_setting.restype = ct.c_int

        L.libusb_clear_halt.argtypes = [ct.c_void_p, ct.c_ubyte]
        L.libusb_clear_halt.restype = ct.c_int

        L.libusb_reset_device.argtypes = [ct.c_void_p]
        L.libusb_reset_device.restype = ct.c_int

        L.libusb_alloc_transfer.argtypes = [ct.c_int]
        L.libusb_alloc_transfer.restype = ct.POINTER(_Transfer)

        L.libusb_free_transfer.argtypes = [ct.POINTER(_Transfer)]
        L.libusb_free_transfer.restype = None

        L.libusb_submit_transfer.argtypes = [ct.POINTER(_Transfer)]
        L.libusb_submit_transfer.restype = ct.c_int

        L.libusb_cancel_transfer.argtypes = [ct.POINTER(_Transfer)]
        L.libusb_cancel_transfer.restype = ct.c_int

        L.libusb_handle_events_timeout_completed.argtypes = [ct.c_void_p, ct.POINTER(_Timeval), ct.POINTER(ct.c_int)]
        L.libusb_handle_events_timeout_completed.restype = ct.c_int

        L.libusb_strerror.argtypes = [ct.c_int]
        L.libusb_strerror.restype = ct.c_char_p


# ══════════════════════════════════════════════════════════════════════════════
# Wire Framing Helpers (TCP + Optional zlib Compression)
# ══════════════════════════════════════════════════════════════════════════════
def recv_exact(sock: socket.socket, n: int) -> bytes | None:
    """Read exactly n bytes from socket, returning None on clean EOF or error."""
    if n == 0:
        return b""
    chunks = []
    remaining = n
    while remaining > 0:
        try:
            chunk = sock.recv(remaining)
        except (OSError, TimeoutError):
            return None
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def send_bw_frame(sock: socket.socket, msg_type: int, payload: bytes,
                  lock: threading.Lock | None = None, compress: bool = True) -> bool:
    """Send a BhavyaWire framed message with optional zlib compression."""
    flags = 0
    if compress and len(payload) >= 512:
        comp = zlib.compress(payload, level=1)
        if len(comp) + 8 < len(payload):
            payload = comp
            flags |= BW_FLAG_ZLIB
    pkt = _BW_HDR_STRUCT.pack(BHAVYAWIRE_MAGIC, msg_type, flags, len(payload)) + payload
    try:
        if lock:
            with lock:
                sock.sendall(pkt)
        else:
            sock.sendall(pkt)
        return True
    except OSError:
        return False


def recv_bw_frame(sock: socket.socket) -> tuple[int, bytes] | None:
    """Receive and decompress a BhavyaWire framed message."""
    hdr = recv_exact(sock, _BW_HDR_STRUCT.size)
    if not hdr:
        return None
    magic, msg_type, flags, length = _BW_HDR_STRUCT.unpack(hdr)
    if magic != BHAVYAWIRE_MAGIC or length > 64 * 1024 * 1024:
        return None
    payload = recv_exact(sock, length)
    if payload is None:
        return None
    if flags & BW_FLAG_ZLIB:
        try:
            payload = zlib.decompress(payload)
        except zlib.error:
            return None
    return msg_type, payload


# ══════════════════════════════════════════════════════════════════════════════
# UsbDk Device Metadata & USB/IP Descriptor Serialization
# ══════════════════════════════════════════════════════════════════════════════
def pack_usbip_device_record(dev: dict, include_interfaces: bool = True) -> bytes:
    """Serialize device metadata into USB/IP wire USBIP_DEVICE (+ interface tuples)."""
    bus_id_b = dev["bus_id"].encode("utf-8")[:31]
    path_b = f"/bhavya/usb/{dev['bus_id']}".encode("utf-8")[:255]
    head = _USBIP_DEV_HEAD.pack(
        path_b,
        bus_id_b,
        dev["busnum"],
        dev["devnum"],
        dev["speed"],
        dev["vid"],
        dev["pid"],
        dev["bcd_device"],
        dev["bDeviceClass"],
        dev["bDeviceSubClass"],
        dev["bDeviceProtocol"],
        dev["bConfigurationValue"],
        dev["bNumConfigurations"],
        len(dev["interfaces"]),
    )
    if not include_interfaces:
        return head
    iface_bytes = b"".join(
        struct.pack(">BBBB", ic, isc, ip, 0) for ic, isc, ip in dev["interfaces"]
    )
    return head + iface_bytes


def parse_usbip_devlist_payload(payload: bytes) -> list[dict]:
    """Decode OP_REP_DEVLIST body (num_devices + device records) sent inside BW_DEVLIST_RESP."""
    if len(payload) < 4:
        return []
    (num_devs,) = struct.unpack(">I", payload[:4])
    pos = 4
    out = []
    for _ in range(num_devs):
        if pos + _USBIP_DEV_HEAD.size > len(payload):
            break
        fields = _USBIP_DEV_HEAD.unpack_from(payload, pos)
        pos += _USBIP_DEV_HEAD.size
        path_raw, bus_raw, busnum, devnum, speed, vid, pid, bcd, dc, dsc, dp, cfg_v, num_cfg, num_if = fields
        ifaces = []
        for _ in range(num_if):
            if pos + 4 > len(payload):
                break
            ic, isc, ip, _ = struct.unpack_from(">BBBB", payload, pos)
            ifaces.append((ic, isc, ip))
            pos += 4
        out.append({
            "path": path_raw.split(b"\x00", 1)[0].decode("utf-8", "replace"),
            "bus_id": bus_raw.split(b"\x00", 1)[0].decode("utf-8", "replace"),
            "busnum": busnum, "devnum": devnum, "speed": speed,
            "vid": vid, "pid": pid, "bcd_device": bcd,
            "bDeviceClass": dc, "bDeviceSubClass": dsc, "bDeviceProtocol": dp,
            "bConfigurationValue": cfg_v, "bNumConfigurations": num_cfg,
            "interfaces": ifaces,
        })
    return out


# ══════════════════════════════════════════════════════════════════════════════
# Windows Registry Friendly Name & Device Category Resolver (< 1 ms, Zero Blink)
# ══════════════════════════════════════════════════════════════════════════════
_GENERIC_USB_NAMES = {
    "", "usb composite device", "usb input device", "usb mass storage device",
    "usb printing support", "usb device", "generic usb hub", "winusb device",
    "unknown usb device", "virtualbox usb", "usb root hub",
}

_SERVICE_TO_CATEGORY = {
    "meusb": "Biometric",
    "mfs": "Biometric",
    "bthusb": "Bluetooth",
    "usbvideo": "Camera",
    "usbprint": "Printer",
    "usbstor": "Storage / Pendrive",
    "uaspstor": "Storage / Pendrive",
    "usbser": "Serial / COM",
    "hidusb": "Mouse / Keyboard",
    "usbaudio": "Audio",
    "usbaudio2": "Audio",
}

_IFACE_CLASS_TO_CATEGORY = {
    0x01: "Audio",
    0x02: "Serial / Modem",
    0x03: "Mouse / Keyboard",
    0x06: "Camera / Scanner",
    0x07: "Printer",
    0x08: "Storage / Pendrive",
    0x0B: "Smart Card",
    0x0E: "Camera",
    0xE0: "Bluetooth",
    0xFF: "Biometric / Vendor",
}

_NAME_RESOLVE_CACHE: dict[tuple, tuple[str, str]] = {}


def _strip_inf_prefix(val: str) -> str:
    val = (val or "").strip()
    if val.startswith("@") and ";" in val:
        return val.split(";", 1)[1].strip()
    return val


def _infer_category(name: str, service: str = "", iface_classes: list | None = None) -> str:
    low = (name or "").lower()
    svc = (service or "").lower()
    if any(k in low for k in ("mantra", "mfs", "morpho", "biometric", "finger", "secugen", "startek", "precision")):
        return "Biometric"
    if any(k in low for k in ("camera", "webcam", "uvc", "video")):
        return "Camera"
    if "bluetooth" in low:
        return "Bluetooth"
    if any(k in low for k in ("printer", "epson", "canon", "hp laser", "brother", "thermal")):
        return "Printer"
    if any(k in low for k in ("scanner", "twain")):
        return "Scanner"
    if any(k in low for k in ("mass storage", "pendrive", "flash", "sandisk", "kingston", "disk")):
        return "Storage / Pendrive"
    if any(k in low for k in ("mouse", "keyboard", "2.4g", "receiver", "hid")):
        return "Mouse / Keyboard"
    if any(k in low for k in ("serial", "uart", "ch340", "cp210", "ftdi", "pl2303", "arduino")):
        return "Serial / COM"
    if svc in _SERVICE_TO_CATEGORY:
        return _SERVICE_TO_CATEGORY[svc]
    for ic, _isc, _ip in (iface_classes or []):
        if ic in _IFACE_CLASS_TO_CATEGORY:
            return _IFACE_CLASS_TO_CATEGORY[ic]
    return "USB Device"


def _read_winreg_usb_info(vid: int, pid: int, instance_id: str = "") -> tuple[str, str, str]:
    """Return (best_desc, mfg, service) from HKLM\\SYSTEM\\CurrentControlSet\\Enum\\USB."""
    if os.name != "nt":
        return "", "", ""
    try:
        import winreg
    except ImportError:
        return "", "", ""

    subpath = rf"SYSTEM\CurrentControlSet\Enum\USB\VID_{vid:04X}&PID_{pid:04X}"
    best_desc = best_mfg = best_svc = ""
    fallback_desc = fallback_mfg = fallback_svc = ""
    try:
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subpath)
    except OSError:
        return "", "", ""

    try:
        instances = []
        i = 0
        while True:
            try:
                instances.append(winreg.EnumKey(key, i))
                i += 1
            except OSError:
                break
        if instance_id:
            inst_up = instance_id.upper()
            instances.sort(key=lambda x: 0 if x.upper() == inst_up else 1)

        for inst in instances:
            try:
                ik = winreg.OpenKey(key, inst)
            except OSError:
                continue
            try:
                fn = dd = mfg = svc = ""
                for val_name in ("FriendlyName", "DeviceDesc", "Mfg", "Service"):
                    try:
                        v, _ = winreg.QueryValueEx(ik, val_name)
                        if val_name == "FriendlyName":
                            fn = _strip_inf_prefix(str(v))
                        elif val_name == "DeviceDesc":
                            dd = _strip_inf_prefix(str(v))
                        elif val_name == "Mfg":
                            mfg = _strip_inf_prefix(str(v))
                        elif val_name == "Service":
                            svc = str(v).strip()
                    except OSError:
                        pass
                if svc.lower() in ("vboxusb", "vboxusbmon") or "virtualbox" in dd.lower():
                    continue
                cand = fn or dd
                if cand and cand.lower() not in _GENERIC_USB_NAMES:
                    best_desc, best_mfg, best_svc = cand, mfg, svc
                    break
                if cand and not fallback_desc:
                    fallback_desc, fallback_mfg, fallback_svc = cand, mfg, svc
            finally:
                winreg.CloseKey(ik)
    finally:
        winreg.CloseKey(key)

    return (best_desc or fallback_desc), (best_mfg or fallback_mfg), (best_svc or fallback_svc)


def resolve_usb_device_identity(vid: int, pid: int, instance_id: str = "",
                                iface_classes: list | None = None,
                                usb_name: str = "") -> tuple[str, str]:
    """Return clear (display_name, category) combining USB string + Windows Registry + Interface Class."""
    cache_key = (vid, pid, instance_id, usb_name, tuple(iface_classes or ()))
    cached = _NAME_RESOLVE_CACHE.get(cache_key)
    if cached:
        return cached

    reg_desc, reg_mfg, reg_svc = _read_winreg_usb_info(vid, pid, instance_id)
    usb_clean = (usb_name or "").strip()
    if usb_clean.startswith("USB Device ("):
        usb_clean = ""

    # Choose the clearest non-generic human name
    if reg_desc and reg_desc.lower() not in _GENERIC_USB_NAMES and (not usb_clean or usb_clean.lower() in _GENERIC_USB_NAMES):
        name = reg_desc
    elif usb_clean:
        name = usb_clean
    elif reg_desc and reg_desc.lower() not in _GENERIC_USB_NAMES:
        name = reg_desc
    else:
        cat_guess = _infer_category(reg_desc or usb_clean, reg_svc, iface_classes)
        if reg_mfg and "standard" not in reg_mfg.lower() and "generic" not in reg_mfg.lower():
            name = f"{reg_mfg} {cat_guess}".strip()
        elif reg_desc:
            name = f"{reg_desc} ({cat_guess})"
        else:
            name = f"{cat_guess} ({vid:04X}:{pid:04X})"

    category = _infer_category(f"{name} {reg_desc}", reg_svc, iface_classes)
    res = (name, category)
    _NAME_RESOLVE_CACHE[cache_key] = res
    return res


def _parse_raw_config_descriptor(raw: bytes) -> tuple[int, list, dict]:
    """Parse raw USB configuration descriptor bytes -> (bConfigurationValue, interfaces, ep_types)."""
    cfg_val = 1
    ifaces = []
    ep_types = {}
    pos = 0
    n = len(raw)
    cur_alt = 0
    while pos + 2 <= n:
        blen = raw[pos]
        btype = raw[pos + 1]
        if blen < 2 or pos + blen > n:
            break
        if btype == 2 and blen >= 6:  # CONFIGURATION
            cfg_val = raw[pos + 5]
        elif btype == 4 and blen >= 8:  # INTERFACE
            cur_alt = raw[pos + 3]
            if cur_alt == 0:
                ifaces.append((raw[pos + 5], raw[pos + 6], raw[pos + 7]))
        elif btype == 5 and blen >= 5:  # ENDPOINT
            addr = raw[pos + 2]
            attr = raw[pos + 3]
            ep_types[(addr & 0x0F, 1 if (addr & 0x80) else 0)] = attr & 0x03
        pos += blen
    return cfg_val, ifaces, ep_types


# ══════════════════════════════════════════════════════════════════════════════
# Native UsbDkHelper.dll Direct Backend (Zero libusb-1.0.30 Bugs!)
# ══════════════════════════════════════════════════════════════════════════════
class _UsbDkDeviceId(ct.Structure):
    _fields_ = [("DeviceID", ct.c_wchar * 200), ("InstanceID", ct.c_wchar * 200)]


class _UsbDkDeviceInfo(ct.Structure):
    _fields_ = [
        ("ID", _UsbDkDeviceId),
        ("FilterID", ct.c_ulonglong),
        ("Port", ct.c_ulonglong),
        ("Speed", ct.c_ulonglong),
        ("DeviceDescriptor", ct.c_ubyte * 18),
    ]


class _UsbDkConfigDescReq(ct.Structure):
    _fields_ = [("ID", _UsbDkDeviceId), ("Index", ct.c_ulonglong)]


class _UsbDkGenTransferResult(ct.Structure):
    _fields_ = [("BytesTransferred", ct.c_ulonglong), ("UsbdStatus", ct.c_ulonglong)]


class _UsbDkTransferResult(ct.Structure):
    _fields_ = [("GenResult", _UsbDkGenTransferResult), ("IsochronousResultsArray", ct.c_void_p)]


class _UsbDkTransferReq(ct.Structure):
    _fields_ = [
        ("EndpointAddress", ct.c_ulonglong),
        ("Buffer", ct.c_void_p),
        ("BufferLength", ct.c_ulonglong),
        ("TransferType", ct.c_ulonglong),
        ("IsochronousPacketsArraySize", ct.c_ulonglong),
        ("IsochronousPacketsArray", ct.c_void_p),
        ("Result", _UsbDkTransferResult),
    ]


class _UsbDkIsoResult(ct.Structure):
    _fields_ = [("ActualLength", ct.c_ulonglong), ("TransferResult", ct.c_ulonglong)]


class _Overlapped(ct.Structure):
    _fields_ = [
        ("Internal", ct.c_void_p),
        ("InternalHigh", ct.c_void_p),
        ("Offset", ct.c_ulong),
        ("OffsetHigh", ct.c_ulong),
        ("hEvent", ct.c_void_p),
    ]


# Map USB descriptor bmAttributes (0=Ctrl,1=Iso,2=Bulk,3=Int) -> UsbDk USB_DK_TRANSFER_TYPE (0=Ctrl,1=Bulk,2=Int,3=Iso)
_USB_ATTR_TO_USBDK_TYPE = {0: 0, 1: 3, 2: 1, 3: 2}
# Map UsbDk USB_DK_DEVICE_SPEED (0=None,1=Low,2=Full,3=High,4=Super) -> USB/IP speed
_USBDK_TO_USBIP_SPEED = {0: 0, 1: 1, 2: 2, 3: 3, 4: 5}


def _usbd_status_to_errno(usbd_status: int) -> int:
    """Convert 32-bit Windows USBD_STATUS to Linux negative -errno for usbip2_ude.sys."""
    st = usbd_status & 0xFFFFFFFF
    if (st & 0xC0000000) == 0:
        return 0
    if st in (0xC0000004, 0xC0000030):   # STALL_PID / ENDPOINT_HALTED
        return -32                        # -EPIPE
    if st == 0xC0010000:                  # CANCELED
        return -104                       # -ECONNRESET
    if st in (0xC0000011, 0xC0000005, 0xC0000003):  # XACT / BTSTUFF / PID_CHECK
        return -71                        # -EPROTO
    return -5                             # -EIO


class _UsbDkDirectApi:
    """Direct ctypes interface to installed UsbDkHelper.dll (Apache 2.0)."""

    def __init__(self):
        path = next((p for p in (
            r"C:\Program Files\UsbDk Runtime Library\UsbDkHelper.dll",
            r"C:\Program Files (x86)\UsbDk Runtime Library\UsbDkHelper.dll",
        ) if os.path.isfile(p)), "")
        if not path:
            raise FileNotFoundError("UsbDkHelper.dll not found")
        self.dll = ct.WinDLL(path)
        self.k32 = ct.WinDLL("kernel32", use_last_error=True)
        D = self.dll
        D.UsbDk_GetDevicesList.argtypes = [ct.POINTER(ct.POINTER(_UsbDkDeviceInfo)), ct.POINTER(ct.c_ulong)]
        D.UsbDk_GetDevicesList.restype = ct.c_int
        D.UsbDk_ReleaseDevicesList.argtypes = [ct.POINTER(_UsbDkDeviceInfo)]
        D.UsbDk_GetConfigurationDescriptor.argtypes = [ct.POINTER(_UsbDkConfigDescReq), ct.POINTER(ct.POINTER(ct.c_ubyte)), ct.POINTER(ct.c_ulong)]
        D.UsbDk_GetConfigurationDescriptor.restype = ct.c_int
        D.UsbDk_ReleaseConfigurationDescriptor.argtypes = [ct.POINTER(ct.c_ubyte)]
        D.UsbDk_StartRedirect.argtypes = [ct.POINTER(_UsbDkDeviceId)]
        D.UsbDk_StartRedirect.restype = ct.c_void_p
        D.UsbDk_StopRedirect.argtypes = [ct.c_void_p]
        D.UsbDk_StopRedirect.restype = ct.c_int
        D.UsbDk_GetRedirectorSystemHandle.argtypes = [ct.c_void_p]
        D.UsbDk_GetRedirectorSystemHandle.restype = ct.c_void_p
        D.UsbDk_ReadPipe.argtypes = [ct.c_void_p, ct.POINTER(_UsbDkTransferReq), ct.POINTER(_Overlapped)]
        D.UsbDk_ReadPipe.restype = ct.c_int
        D.UsbDk_WritePipe.argtypes = [ct.c_void_p, ct.POINTER(_UsbDkTransferReq), ct.POINTER(_Overlapped)]
        D.UsbDk_WritePipe.restype = ct.c_int
        D.UsbDk_SetAltsetting.argtypes = [ct.c_void_p, ct.c_ulonglong, ct.c_ulonglong]
        D.UsbDk_SetAltsetting.restype = ct.c_int
        D.UsbDk_ResetPipe.argtypes = [ct.c_void_p, ct.c_ulonglong]
        D.UsbDk_ResetPipe.restype = ct.c_int
        D.UsbDk_AbortPipe.argtypes = [ct.c_void_p, ct.c_ulonglong]
        D.UsbDk_AbortPipe.restype = ct.c_int

        K = self.k32
        K.CreateEventW.argtypes = [ct.c_void_p, ct.c_int, ct.c_int, ct.c_wchar_p]
        K.CreateEventW.restype = ct.c_void_p
        K.CloseHandle.argtypes = [ct.c_void_p]
        K.CloseHandle.restype = ct.c_int
        K.WaitForSingleObject.argtypes = [ct.c_void_p, ct.c_ulong]
        K.WaitForSingleObject.restype = ct.c_ulong
        K.GetOverlappedResult.argtypes = [ct.c_void_p, ct.POINTER(_Overlapped), ct.POINTER(ct.c_ulong), ct.c_int]
        K.GetOverlappedResult.restype = ct.c_int
        K.CancelIoEx.argtypes = [ct.c_void_p, ct.POINTER(_Overlapped)]
        K.CancelIoEx.restype = ct.c_int

    def enumerate_devices(self) -> list[dict]:
        arr = ct.POINTER(_UsbDkDeviceInfo)()
        cnt = ct.c_ulong(0)
        if not self.dll.UsbDk_GetDevicesList(ct.byref(arr), ct.byref(cnt)):
            return []
        devs = []
        try:
            for i in range(cnt.value):
                info = arr[i]
                dd = bytes(info.DeviceDescriptor[:18])
                if len(dd) < 18:
                    continue
                bClass, bSub, bProto = dd[4], dd[5], dd[6]
                vid, pid, bcd = struct.unpack("<HHH", dd[8:14])
                num_cfg = dd[17]
                if bClass == 0x09 or vid == 0x1D6B:
                    continue

                req = _UsbDkConfigDescReq(ID=info.ID, Index=0)
                cd_ptr = ct.POINTER(ct.c_ubyte)()
                cd_len = ct.c_ulong(0)
                cfg_val, ifaces, ep_types = 1, [], {}
                if self.dll.UsbDk_GetConfigurationDescriptor(ct.byref(req), ct.byref(cd_ptr), ct.byref(cd_len)) and cd_ptr:
                    try:
                        cfg_val, ifaces, ep_types = _parse_raw_config_descriptor(bytes(cd_ptr[:cd_len.value]))
                    finally:
                        self.dll.UsbDk_ReleaseConfigurationDescriptor(cd_ptr)

                busnum = int(info.FilterID)
                portnum = int(info.Port)
                devs.append({
                    "bus_id": f"{busnum}-{portnum}",
                    "busnum": busnum,
                    "devnum": portnum,
                    "vid": vid,
                    "pid": pid,
                    "vid_pid": f"{vid:04x}:{pid:04x}",
                    "bcd_device": bcd,
                    "speed": _USBDK_TO_USBIP_SPEED.get(int(info.Speed), 2),
                    "bDeviceClass": bClass,
                    "bDeviceSubClass": bSub,
                    "bDeviceProtocol": bProto,
                    "bConfigurationValue": cfg_val,
                    "bNumConfigurations": num_cfg,
                    "interfaces": ifaces,
                    "ep_types": ep_types,
                    "dev_id_str": info.ID.DeviceID,
                    "inst_id_str": info.ID.InstanceID,
                    "_usbdk_id": _UsbDkDeviceId(DeviceID=info.ID.DeviceID, InstanceID=info.ID.InstanceID),
                })
        finally:
            if arr:
                self.dll.UsbDk_ReleaseDevicesList(arr)
        return devs


class _ActiveUsbDkSession:
    """Captures one USB device directly via UsbDkHelper.dll and runs concurrent OVERLAPPED URBs."""

    def __init__(self, uapi: _UsbDkDirectApi, redirect_handle: ct.c_void_p,
                 dev_info: dict, send_fn):
        self.uapi = uapi
        self.handle = redirect_handle
        self.sys_handle = uapi.dll.UsbDk_GetRedirectorSystemHandle(redirect_handle)
        self.dev_info = dev_info
        self.send_fn = send_fn
        self.ep_types: dict[tuple[int, int], int] = dict(dev_info.get("ep_types", {}))
        self.lock = threading.Lock()
        self.closed = False
        self.pending: dict[int, dict] = {}   # seqnum -> {"ov": _Overlapped, "cancelled": bool}
        self.exec = ThreadPoolExecutor(max_workers=24, thread_name_prefix="bw-udk")

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            items = list(self.pending.values())
        for item in items:
            item["cancelled"] = True
            try:
                self.uapi.k32.CancelIoEx(self.sys_handle, ct.byref(item["ov"]))
            except Exception:
                pass
        self.exec.shutdown(wait=False)
        try:
            self.uapi.dll.UsbDk_StopRedirect(self.handle)
        except Exception:
            pass

    def _send_ret_submit(self, seqnum: int, status: int, actual_len: int,
                         data: bytes = b"", start_frame: int = 0,
                         num_iso: int = 0, err_count: int = 0, iso_bytes: bytes = b""):
        hdr = _USBIP_BASIC.pack(USBIP_RET_SUBMIT, seqnum, 0, 0, 0)
        body = _USBIP_RET_SUB.pack(status, actual_len, start_frame, num_iso, err_count, b"\x00" * 8)
        self.send_fn(BW_URB_RET, hdr + body + data + iso_bytes)

    def handle_submit(self, payload: bytes):
        if len(payload) < 48 or self.closed:
            return
        _cmd, seqnum, _devid, direction, ep = _USBIP_BASIC.unpack_from(payload, 0)
        _t_flags, buf_len, _sf, num_pkts, _iv, setup = _USBIP_CMD_SUB.unpack_from(payload, 20)
        pos = 48
        out_data = b""
        if direction == 0 and buf_len > 0:
            out_data = payload[pos:pos + buf_len]
            pos += len(out_data)
        iso_descs = []
        if num_pkts > 0 and ep != 0:
            for _ in range(num_pkts):
                if pos + 16 <= len(payload):
                    iso_descs.append(_USBIP_ISO_DESC.unpack_from(payload, pos))
                    pos += 16
        self.exec.submit(self._run_urb, seqnum, direction, ep, buf_len, out_data, setup, num_pkts, iso_descs)

    def handle_unlink(self, payload: bytes):
        if len(payload) < 48 or self.closed:
            return
        _, cmd_seq, _, _, _ = _USBIP_BASIC.unpack_from(payload, 0)
        (target_seq,) = struct.unpack_from(">I", payload, 20)
        with self.lock:
            rec = self.pending.get(target_seq)
            if rec:
                rec["unlink_cmd_seq"] = cmd_seq
                rec["cancelled"] = True
        if rec:
            self.uapi.k32.CancelIoEx(self.sys_handle, ct.byref(rec["ov"]))
        else:
            hdr = _USBIP_BASIC.pack(USBIP_RET_UNLINK, cmd_seq, 0, 0, 0)
            self.send_fn(BW_URB_UNLINK_RET, hdr + struct.pack(">i24s", 0, b"\x00" * 24))

    def _run_urb(self, seqnum: int, direction: int, ep: int, buf_len: int,
                 out_data: bytes, setup: bytes, num_pkts: int, iso_descs: list):
        if self.closed:
            return
        # Handle special device-state requests using UsbDk helper functions directly
        if ep == 0 and len(setup) == 8:
            bm_req, b_req, w_val, w_idx, _w_len = struct.unpack("<BBHHH", setup)
            if bm_req == 0x00 and b_req == 0x09:   # SET_CONFIGURATION (UsbDk device already configured)
                self._send_ret_submit(seqnum, 0, 0)
                return
            if bm_req == 0x01 and b_req == 0x0B:   # SET_INTERFACE
                ok = self.uapi.dll.UsbDk_SetAltsetting(self.handle, w_idx, w_val)
                self._send_ret_submit(seqnum, 0 if ok else -5, 0)
                return
            if bm_req == 0x02 and b_req == 0x01 and w_val == 0:   # CLEAR_HALT
                ok = self.uapi.dll.UsbDk_ResetPipe(self.handle, w_idx & 0xFF)
                self._send_ret_submit(seqnum, 0 if ok else -5, 0)
                return

        if ep == 0:
            dk_type = 0   # ControlTransferType
            ep_addr = 0
            total_len = 8 + max(0, buf_len)
            buf = (ct.c_ubyte * total_len)()
            ct.memmove(buf, setup, 8)
            if direction == 0 and out_data:
                ct.memmove(ct.byref(buf, 8), out_data, min(len(out_data), max(0, buf_len)))
            iso_cnt = 0
        else:
            usb_attr = self.ep_types.get((ep & 0x0F, direction), 2)
            dk_type = _USB_ATTR_TO_USBDK_TYPE.get(usb_attr, 1)
            ep_addr = (ep & 0x0F) | (0x80 if direction == 1 else 0x00)
            total_len = max(0, buf_len)
            buf = (ct.c_ubyte * max(1, total_len))()
            if direction == 0 and out_data:
                ct.memmove(buf, out_data, min(len(out_data), total_len))
            iso_cnt = len(iso_descs) if dk_type == 3 else 0

        req = _UsbDkTransferReq()
        req.EndpointAddress = ep_addr
        req.Buffer = ct.cast(buf, ct.c_void_p)
        req.BufferLength = total_len
        req.TransferType = dk_type

        iso_pkts_arr = iso_res_arr = None
        if iso_cnt > 0:
            iso_pkts_arr = (ct.c_ulonglong * iso_cnt)(*(p[1] for p in iso_descs))
            iso_res_arr = (_UsbDkIsoResult * iso_cnt)()
            req.IsochronousPacketsArraySize = iso_cnt
            req.IsochronousPacketsArray = ct.cast(iso_pkts_arr, ct.c_void_p)
            req.Result.IsochronousResultsArray = ct.cast(iso_res_arr, ct.c_void_p)

        ev = self.uapi.k32.CreateEventW(None, 1, 0, None)
        if not ev:
            self._send_ret_submit(seqnum, -12, 0)
            return
        ov = _Overlapped()
        ov.hEvent = ev
        rec = {"ov": ov, "cancelled": False, "unlink_cmd_seq": None}
        with self.lock:
            if self.closed:
                self.uapi.k32.CloseHandle(ev)
                return
            self.pending[seqnum] = rec

        try:
            fn = self.uapi.dll.UsbDk_ReadPipe if direction == 1 else self.uapi.dll.UsbDk_WritePipe
            tres = fn(self.handle, ct.byref(req), ct.byref(ov))
            if tres == 0:   # TransferFailure
                self._send_ret_submit(seqnum, -5, 0)
                return
            if tres == 2:   # TransferSuccessAsync
                timeout_ms = 5000 if ep == 0 else 15000
                w = self.uapi.k32.WaitForSingleObject(ev, timeout_ms)
                if w != 0:   # timeout or error
                    self.uapi.k32.CancelIoEx(self.sys_handle, ct.byref(ov))
                    dummy = ct.c_ulong(0)
                    self.uapi.k32.GetOverlappedResult(self.sys_handle, ct.byref(ov), ct.byref(dummy), 1)
                    if rec.get("unlink_cmd_seq") is not None:
                        hdr = _USBIP_BASIC.pack(USBIP_RET_UNLINK, rec["unlink_cmd_seq"], 0, 0, 0)
                        self.send_fn(BW_URB_UNLINK_RET, hdr + struct.pack(">i24s", -104, b"\x00" * 24))
                    else:
                        self._send_ret_submit(seqnum, -110, 0)
                    return
                dummy = ct.c_ulong(0)
                self.uapi.k32.GetOverlappedResult(self.sys_handle, ct.byref(ov), ct.byref(dummy), 1)

            if rec.get("unlink_cmd_seq") is not None and rec.get("cancelled"):
                hdr = _USBIP_BASIC.pack(USBIP_RET_UNLINK, rec["unlink_cmd_seq"], 0, 0, 0)
                self.send_fn(BW_URB_UNLINK_RET, hdr + struct.pack(">i24s", -104, b"\x00" * 24))
                return

            status = _usbd_status_to_errno(req.Result.GenResult.UsbdStatus)
            actual = int(req.Result.GenResult.BytesTransferred)
            in_bytes = b""
            iso_out = b""
            err_cnt = 0

            if ep == 0:
                if direction == 1 and actual > 0:
                    in_bytes = bytes(buf[8:8 + actual])
            elif iso_cnt > 0:
                offset = 0
                chunks = []
                iso_packed = []
                for i in range(iso_cnt):
                    plen = iso_descs[i][1]
                    ir = iso_res_arr[i]
                    ist = _usbd_status_to_errno(ir.TransferResult)
                    if ist != 0:
                        err_cnt += 1
                    ial = int(ir.ActualLength)
                    iso_packed.append(_USBIP_ISO_DESC.pack(offset, plen, ial, ist))
                    if direction == 1 and ial > 0:
                        chunks.append(bytes(buf[offset:offset + ial]))
                    offset += plen
                if direction == 1:
                    in_bytes = b"".join(chunks)
                actual = len(in_bytes) if direction == 1 else actual
                iso_out = b"".join(iso_packed)
            else:
                if direction == 1 and actual > 0:
                    in_bytes = bytes(buf[:actual])

            self._send_ret_submit(
                seqnum, status, actual, data=in_bytes,
                num_iso=iso_cnt, err_count=err_cnt, iso_bytes=iso_out
            )
        finally:
            with self.lock:
                self.pending.pop(seqnum, None)
            self.uapi.k32.CloseHandle(ev)


# ══════════════════════════════════════════════════════════════════════════════
# Server Side: UsbDk Capture Manager & BhavyaWire USB Device Session
# ══════════════════════════════════════════════════════════════════════════════
class _ActiveUsbSession:
    """Manages one UsbDk-captured USB device and dispatches concurrent async URBs."""

    def __init__(self, api: _LibUsbApi, ctx: ct.c_void_p, dev_handle: ct.c_void_p,
                 dev_info: dict, send_fn):
        self.api = api
        self.ctx = ctx
        self.handle = dev_handle
        self.dev_info = dev_info
        self.send_fn = send_fn      # fn(msg_type: int, payload: bytes) -> bool
        self.lock = threading.Lock()
        self.closed = False
        self.claimed_ifaces: set[int] = set()
        self.ep_types: dict[tuple[int, int], int] = dict(dev_info.get("ep_types", {}))
        self.pending: dict[int, dict] = {}
        self.unlinked: dict[int, int] = {}   # target_urb_seq -> unlink_cmd_seq
        self.ctrl_exec = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bw-ctrl")
        self._auto_claim_current_config()

    def _auto_claim_current_config(self):
        dev_ptr = self.api.lib.libusb_ref_device(self.dev_info["_raw_ptr"])
        try:
            cfg_ptr = ct.POINTER(_ConfigDescriptor)()
            rc = self.api.lib.libusb_get_active_config_descriptor(dev_ptr, ct.byref(cfg_ptr))
            if rc != 0 or not cfg_ptr:
                rc = self.api.lib.libusb_get_config_descriptor(dev_ptr, 0, ct.byref(cfg_ptr))
            if rc == 0 and cfg_ptr:
                try:
                    self._refresh_ep_map_from_cfg(cfg_ptr.contents)
                    for i in range(cfg_ptr.contents.bNumInterfaces):
                        if self.api.lib.libusb_claim_interface(self.handle, i) == 0:
                            self.claimed_ifaces.add(i)
                finally:
                    self.api.lib.libusb_free_config_descriptor(cfg_ptr)
        finally:
            self.api.lib.libusb_unref_device(dev_ptr)

    def _refresh_ep_map_from_cfg(self, cfg: _ConfigDescriptor):
        ep_map: dict[tuple[int, int], int] = {}
        for i in range(cfg.bNumInterfaces):
            iface = cfg.interface[i]
            for a in range(iface.num_altsetting):
                alt = iface.altsetting[a]
                for e in range(alt.bNumEndpoints):
                    epd = alt.endpoint[e]
                    addr = epd.bEndpointAddress
                    ep_num = addr & 0x0F
                    direction = 1 if (addr & 0x80) else 0
                    ttype = epd.bmAttributes & 0x03
                    ep_map[(ep_num, direction)] = ttype
        self.ep_types = ep_map

    def release_all_interfaces(self):
        for iface in list(self.claimed_ifaces):
            try:
                self.api.lib.libusb_release_interface(self.handle, iface)
            except Exception:
                pass
        self.claimed_ifaces.clear()

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            pending_items = list(self.pending.values())
        for item in pending_items:
            try:
                self.api.lib.libusb_cancel_transfer(item["xfer"])
            except Exception:
                pass
        time.sleep(0.05)
        self.release_all_interfaces()
        try:
            self.api.lib.libusb_close(self.handle)
        except Exception:
            pass
        self.ctrl_exec.shutdown(wait=False)

    def _send_ret_submit(self, seqnum: int, status: int, actual_len: int,
                         data: bytes = b"", start_frame: int = 0,
                         num_iso: int = 0, err_count: int = 0, iso_bytes: bytes = b""):
        hdr = _USBIP_BASIC.pack(USBIP_RET_SUBMIT, seqnum, 0, 0, 0)
        body = _USBIP_RET_SUB.pack(status, actual_len, start_frame, num_iso, err_count, b"\x00" * 8)
        self.send_fn(BW_URB_RET, hdr + body + data + iso_bytes)

    def handle_submit(self, payload: bytes):
        if len(payload) < 48 or self.closed:
            return
        cmd, seqnum, devid, direction, ep = _USBIP_BASIC.unpack_from(payload, 0)
        t_flags, buf_len, start_frame, num_pkts, interval, setup = _USBIP_CMD_SUB.unpack_from(payload, 20)
        pos = 48
        out_data = b""
        if direction == 0 and buf_len > 0:
            out_data = payload[pos:pos + buf_len]
            pos += len(out_data)
        iso_descs = []
        if num_pkts > 0 and ep != 0:
            for _ in range(num_pkts):
                if pos + 16 <= len(payload):
                    iso_descs.append(_USBIP_ISO_DESC.unpack_from(payload, pos))
                    pos += 16

        # Intercept standard device-state control requests that UsbDk/libusb manages explicitly
        if ep == 0 and len(setup) == 8:
            bm_req, b_req, w_val, w_idx, w_len = struct.unpack("<BBHHH", setup)
            # SET_CONFIGURATION (bmRequestType=0x00, bRequest=0x09)
            if bm_req == 0x00 and b_req == 0x09:
                self.ctrl_exec.submit(self._do_set_configuration, seqnum, w_val)
                return
            # SET_INTERFACE (bmRequestType=0x01, bRequest=0x0B)
            if bm_req == 0x01 and b_req == 0x0B:
                self.ctrl_exec.submit(self._do_set_interface, seqnum, w_idx, w_val)
                return
            # CLEAR_FEATURE ENDPOINT_HALT (bmRequestType=0x02, bRequest=0x01, wValue=0)
            if bm_req == 0x02 and b_req == 0x01 and w_val == 0:
                self.ctrl_exec.submit(self._do_clear_halt, seqnum, w_idx)
                return

        self._submit_async_xfer(seqnum, direction, ep, buf_len, out_data, setup, num_pkts, iso_descs)

    def _do_set_configuration(self, seqnum: int, cfg_val: int):
        if self.closed:
            return
        self.release_all_interfaces()
        rc = self.api.lib.libusb_set_configuration(self.handle, cfg_val if cfg_val > 0 else -1)
        if rc == 0:
            self._auto_claim_current_config()
        status = _LIBUSB_ERR_TO_ERRNO.get(rc, -5)
        self._send_ret_submit(seqnum, status, 0)

    def _do_set_interface(self, seqnum: int, iface: int, alt: int):
        if self.closed:
            return
        if iface not in self.claimed_ifaces:
            if self.api.lib.libusb_claim_interface(self.handle, iface) == 0:
                self.claimed_ifaces.add(iface)
        rc = self.api.lib.libusb_set_interface_alt_setting(self.handle, iface, alt)
        status = _LIBUSB_ERR_TO_ERRNO.get(rc, -5)
        self._send_ret_submit(seqnum, status, 0)

    def _do_clear_halt(self, seqnum: int, ep_addr: int):
        if self.closed:
            return
        rc = self.api.lib.libusb_clear_halt(self.handle, ep_addr & 0xFF)
        status = _LIBUSB_ERR_TO_ERRNO.get(rc, -5)
        self._send_ret_submit(seqnum, status, 0)

    def _submit_async_xfer(self, seqnum: int, direction: int, ep: int,
                           buf_len: int, out_data: bytes, setup: bytes,
                           num_pkts: int, iso_descs: list):
        if ep == 0:
            xfer_type = 0   # CONTROL
            ep_addr = 0
            total_len = 8 + max(0, buf_len)
            buf = (ct.c_ubyte * total_len)()
            ct.memmove(buf, setup, 8)
            if direction == 0 and out_data:
                copy_n = min(len(out_data), max(0, buf_len))
                ct.memmove(ct.byref(buf, 8), out_data, copy_n)
            iso_cnt = 0
        else:
            xfer_type = self.ep_types.get((ep & 0x0F, direction), 2)   # default BULK
            ep_addr = (ep & 0x0F) | (0x80 if direction == 1 else 0x00)
            total_len = max(0, buf_len)
            buf = (ct.c_ubyte * max(1, total_len))()
            if direction == 0 and out_data:
                copy_n = min(len(out_data), total_len)
                ct.memmove(buf, out_data, copy_n)
            iso_cnt = len(iso_descs) if xfer_type == 1 else 0

        xfer_ptr = self.api.lib.libusb_alloc_transfer(iso_cnt)
        if not xfer_ptr:
            self._send_ret_submit(seqnum, -12, 0)
            return

        def _on_complete(xp):
            try:
                with self.lock:
                    rec = self.pending.pop(seqnum, None)
                    unlink_cmd_seq = self.unlinked.pop(seqnum, None)
                if rec is None:
                    self.api.lib.libusb_free_transfer(xp)
                    return

                xf = xp.contents
                if unlink_cmd_seq is not None and xf.status == 3:
                    # Completed cancellation requested by CMD_UNLINK
                    hdr = _USBIP_BASIC.pack(USBIP_RET_UNLINK, unlink_cmd_seq, 0, 0, 0)
                    body = struct.pack(">i24s", -104, b"\x00" * 24)
                    self.send_fn(BW_URB_UNLINK_RET, hdr + body)
                    self.api.lib.libusb_free_transfer(xp)
                    return

                status = _XFER_STATUS_TO_ERRNO.get(xf.status, -5)
                actual = max(0, xf.actual_length)
                in_bytes = b""
                iso_out = b""
                err_cnt = 0

                if xfer_type == 0:
                    if direction == 1 and actual > 0:
                        in_bytes = bytes(rec["buf"][8:8 + actual])
                elif iso_cnt > 0:
                    iso_arr = ct.cast(
                        ct.addressof(xf) + _Transfer.iso_packet_desc.offset,
                        ct.POINTER(_IsoPacketDescriptor * iso_cnt)
                    ).contents
                    offset = 0
                    chunks = []
                    iso_packed = []
                    for i in range(iso_cnt):
                        ip = iso_arr[i]
                        ist = _XFER_STATUS_TO_ERRNO.get(ip.status, -5)
                        if ist != 0:
                            err_cnt += 1
                        ial = ip.actual_length
                        iso_packed.append(_USBIP_ISO_DESC.pack(offset, ip.length, ial, ist))
                        if direction == 1 and ial > 0:
                            chunks.append(bytes(rec["buf"][offset:offset + ial]))
                        offset += ip.length
                    if direction == 1:
                        in_bytes = b"".join(chunks)
                    actual = len(in_bytes) if direction == 1 else actual
                    iso_out = b"".join(iso_packed)
                else:
                    if direction == 1 and actual > 0:
                        in_bytes = bytes(rec["buf"][:actual])

                self._send_ret_submit(
                    seqnum, status, actual, data=in_bytes,
                    num_iso=iso_cnt, err_count=err_cnt, iso_bytes=iso_out
                )
                self.api.lib.libusb_free_transfer(xp)
            except Exception as e:
                _log.debug(f"URB callback error ({seqnum}): {e}")

        cb = _XFER_CB(_on_complete)
        xf = xfer_ptr.contents
        xf.dev_handle = self.handle
        xf.flags = 0
        xf.endpoint = ep_addr
        xf.type = xfer_type
        xf.timeout = 5000 if xfer_type == 0 else 15000
        xf.length = total_len
        xf.callback = cb
        xf.buffer = ct.cast(buf, ct.POINTER(ct.c_ubyte))
        xf.num_iso_packets = iso_cnt

        if iso_cnt > 0:
            iso_arr = ct.cast(
                ct.addressof(xf) + _Transfer.iso_packet_desc.offset,
                ct.POINTER(_IsoPacketDescriptor * iso_cnt)
            ).contents
            for i, (_, plen, _, _) in enumerate(iso_descs):
                iso_arr[i].length = plen

        with self.lock:
            if self.closed:
                self.api.lib.libusb_free_transfer(xfer_ptr)
                return
            self.pending[seqnum] = {"xfer": xfer_ptr, "buf": buf, "cb": cb}

        rc = self.api.lib.libusb_submit_transfer(xfer_ptr)
        if rc != 0:
            with self.lock:
                self.pending.pop(seqnum, None)
            self.api.lib.libusb_free_transfer(xfer_ptr)
            self._send_ret_submit(seqnum, _LIBUSB_ERR_TO_ERRNO.get(rc, -5), 0)

    def handle_unlink(self, payload: bytes):
        if len(payload) < 48 or self.closed:
            return
        _, cmd_seq, _, _, _ = _USBIP_BASIC.unpack_from(payload, 0)
        (target_seq,) = struct.unpack_from(">I", payload, 20)
        with self.lock:
            rec = self.pending.get(target_seq)
            if rec:
                self.unlinked[target_seq] = cmd_seq
        if rec:
            rc = self.api.lib.libusb_cancel_transfer(rec["xfer"])
            if rc != 0:
                hdr = _USBIP_BASIC.pack(USBIP_RET_UNLINK, cmd_seq, 0, 0, 0)
                self.send_fn(BW_URB_UNLINK_RET, hdr + struct.pack(">i24s", 0, b"\x00" * 24))
        else:
            # Already completed before unlink arrived
            hdr = _USBIP_BASIC.pack(USBIP_RET_UNLINK, cmd_seq, 0, 0, 0)
            self.send_fn(BW_URB_UNLINK_RET, hdr + struct.pack(">i24s", 0, b"\x00" * 24))


class BhavyaUsbManager:
    """
    Server-side UsbDk USB Device Manager + BhavyaWire TCP Server (port 3245).
    Interfaces match UsbManager (`list_devices`, `bind`, `unbind`, `unbind_all`)
    so BhavyaApp can switch engines seamlessly without breaking existing UI logic.
    """

    def __init__(self, port: int = BHAVYAWIRE_PORT):
        self.port = port
        self._api: _LibUsbApi | None = None
        self._ctx: ct.c_void_p | None = None
        self._uapi: _UsbDkDirectApi | None = None
        self._usbdk_active = False
        self._lock = threading.Lock()
        self._shared: set[str] = set()          # bus_ids explicitly shared via UI/client command
        self._attached: dict[str, object] = {}
        self._cached_devs: dict[str, dict] = {}
        self._name_cache: dict[str, str] = {}
        self._srv_sock: socket.socket | None = None
        self._running = False
        self._ev_thread: threading.Thread | None = None
        self._rev_lock = threading.Lock()
        self._rev_peers: dict[str, _RevPeerSession] = {}
        self._init_libusb()

    def _init_libusb(self):
        self._uapi = None
        self._usbdk_active = False
        if is_usbdk_operational():
            try:
                self._uapi = _UsbDkDirectApi()
                self._usbdk_active = True
                _log.info("⚡ BhavyaWire Native UsbDkDirect backend active=True")
            except Exception as e:
                _log.warning(f"UsbDkDirect init error: {e}")

        dll = get_libusb_dll_path()
        if not dll:
            if not self._uapi:
                _log.warning("libusb-1.0.dll not found — BhavyaWire Server unavailable.")
            return
        if self._ctx and self._api:
            try:
                self._api.lib.libusb_exit(self._ctx)
            except Exception:
                pass
            self._ctx = None
        try:
            self._api = _LibUsbApi(dll)
            ctx = ct.c_void_p()
            rc = self._api.lib.libusb_init(ct.byref(ctx))
            if rc != 0:
                _log.error(f"libusb_init failed: {rc}")
                self._api = None
                return
            self._ctx = ctx
            if not self._usbdk_active:
                if is_usbdk_installed():
                    _log.warning("⚠️ UsbDk installed but USB hub filter inactive (restart PC once to activate capture).")
                else:
                    _log.warning("⚠️ UsbDk driver not installed yet; falling back to WinUSB enumeration.")
        except Exception as e:
            _log.error(f"libusb load error: {e}")
            self._api = None

    def is_ready(self) -> bool:
        return (self._uapi is not None) or (self._api is not None and self._ctx is not None)

    def start_server(self) -> bool:
        if self._running:
            return True
        if not self.is_ready():
            self._init_libusb()
        if not self.is_ready():
            return False
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("0.0.0.0", self.port))
            srv.listen(32)
            srv.settimeout(1.0)
            self._srv_sock = srv
            self._running = True
            threading.Thread(target=self._accept_loop, daemon=True, name="bw-srv-accept").start()
            if self._api and self._ctx:
                self._ev_thread = threading.Thread(target=self._event_loop, daemon=True, name="bw-libusb-ev")
                self._ev_thread.start()
            _log.info(f"🚀 BhavyaWire Server listening on TCP port {self.port} (UsbDk={self._usbdk_active})")
            return True
        except Exception as e:
            _log.error(f"BhavyaWire Server failed to start: {e}")
            return False

    def stop_server(self):
        self._running = False
        if self._srv_sock:
            try:
                self._srv_sock.close()
            except Exception:
                pass
            self._srv_sock = None
        with self._rev_lock:
            peers = list(self._rev_peers.values())
            self._rev_peers.clear()
        for p in peers:
            p.close()
        self.unbind_all()

    def _event_loop(self):
        tv = _Timeval(0, 50000)   # 50 ms
        completed = ct.c_int(0)
        while self._running and self._ctx:
            try:
                self._api.lib.libusb_handle_events_timeout_completed(
                    self._ctx, ct.byref(tv), ct.byref(completed)
                )
            except Exception:
                time.sleep(0.05)

    def _read_string_ascii(self, handle: ct.c_void_p, idx: int) -> str:
        if not idx:
            return ""
        buf = (ct.c_ubyte * 128)()
        n = self._api.lib.libusb_get_string_descriptor_ascii(handle, idx, buf, 128)
        if n > 0:
            return bytes(buf[:n]).decode("ascii", "replace").strip()
        return ""

    def _collect_usb_string_names(self) -> dict[str, str]:
        """Non-intrusive read of USB string descriptors via libusb/WinUSB for devices that allow it."""
        names = {}
        if not (self._api and self._ctx):
            return names
        dev_list = ct.POINTER(ct.c_void_p)()
        cnt = self._api.lib.libusb_get_device_list(self._ctx, ct.byref(dev_list))
        if cnt < 0:
            return names
        try:
            for i in range(cnt):
                dev_ptr = dev_list[i]
                if not dev_ptr:
                    break
                dd = _DeviceDescriptor()
                if self._api.lib.libusb_get_device_descriptor(dev_ptr, ct.byref(dd)) != 0:
                    continue
                if dd.bDeviceClass == 0x09 or dd.idVendor == 0x1D6B:
                    continue
                vid_pid = f"{dd.idVendor:04x}:{dd.idProduct:04x}"
                if vid_pid in self._name_cache:
                    names[vid_pid] = self._name_cache[vid_pid]
                    continue
                h = ct.c_void_p()
                if self._api.lib.libusb_open(dev_ptr, ct.byref(h)) == 0:
                    try:
                        mfg = self._read_string_ascii(h, dd.iManufacturer)
                        prod = self._read_string_ascii(h, dd.iProduct)
                        s = f"{mfg} {prod}".strip() if prod else mfg
                        if s:
                            names[vid_pid] = s
                            self._name_cache[vid_pid] = s
                    finally:
                        self._api.lib.libusb_close(h)
        finally:
            self._api.lib.libusb_free_device_list(dev_list, 1)
        return names

    def list_devices(self):
        """Enumerate physical USB devices via native UsbDkDirect (or libusb fallback) with clear Registry names."""
        if not self.is_ready():
            return []

        if self._uapi:
            raw_devs = self._uapi.enumerate_devices()
            usb_strs = self._collect_usb_string_names()
            results = []
            new_cache = {}
            for d in raw_devs:
                bus_id = d["bus_id"]
                vid_pid = d["vid_pid"]
                name, category = resolve_usb_device_identity(
                    d["vid"], d["pid"], d.get("inst_id_str", ""),
                    d.get("interfaces"), usb_strs.get(vid_pid, "")
                )
                with self._lock:
                    if bus_id in self._attached:
                        status = "in_use"
                    elif bus_id in self._shared:
                        status = "shared"
                    else:
                        status = "available"
                d["name"] = name
                d["category"] = category
                d["status"] = status
                new_cache[bus_id] = d
                results.append({
                    "bus_id": bus_id,
                    "vid_pid": vid_pid,
                    "name": name,
                    "category": category,
                    "status": status,
                })
            with self._lock:
                self._cached_devs = new_cache
            return results

        dev_list = ct.POINTER(ct.c_void_p)()
        cnt = self._api.lib.libusb_get_device_list(self._ctx, ct.byref(dev_list))
        if cnt < 0:
            return None

        results = []
        new_cache = {}
        try:
            for i in range(cnt):
                dev_ptr = dev_list[i]
                if not dev_ptr:
                    break
                dd = _DeviceDescriptor()
                if self._api.lib.libusb_get_device_descriptor(dev_ptr, ct.byref(dd)) != 0:
                    continue
                # Skip USB hubs (0x09) and Linux root-hub virtual VID (0x1d6b)
                if dd.bDeviceClass == 0x09 or dd.idVendor == 0x1D6B:
                    continue

                busnum = int(self._api.lib.libusb_get_bus_number(dev_ptr))
                devnum = int(self._api.lib.libusb_get_device_address(dev_ptr))
                ports_buf = (ct.c_ubyte * 8)()
                n_ports = self._api.lib.libusb_get_port_numbers(dev_ptr, ports_buf, 8)
                if n_ports > 0:
                    bus_id = f"{busnum}-" + ".".join(str(ports_buf[k]) for k in range(n_ports))
                else:
                    bus_id = f"{busnum}-{devnum}"

                vid_pid = f"{dd.idVendor:04x}:{dd.idProduct:04x}"
                speed_raw = int(self._api.lib.libusb_get_device_speed(dev_ptr))
                speed = _LIBUSB_TO_USBIP_SPEED.get(speed_raw, 2)

                # Inspect config descriptor (interfaces + endpoint types) without opening device
                ifaces = []
                ep_types = {}
                cfg_val = 1
                cfg_ptr = ct.POINTER(_ConfigDescriptor)()
                rc = -1
                try:
                    rc = self._api.lib.libusb_get_config_descriptor(dev_ptr, 0, ct.byref(cfg_ptr))
                    if rc != 0 or not cfg_ptr:
                        rc = self._api.lib.libusb_get_active_config_descriptor(dev_ptr, ct.byref(cfg_ptr))
                except OSError:
                    rc = -1
                if rc == 0 and cfg_ptr:
                    try:
                        cfg = cfg_ptr.contents
                        cfg_val = int(cfg.bConfigurationValue)
                        for ii in range(cfg.bNumInterfaces):
                            iface = cfg.interface[ii]
                            if iface.num_altsetting > 0:
                                alt0 = iface.altsetting[0]
                                ifaces.append((alt0.bInterfaceClass, alt0.bInterfaceSubClass, alt0.bInterfaceProtocol))
                            for aa in range(iface.num_altsetting):
                                alt = iface.altsetting[aa]
                                for ee in range(alt.bNumEndpoints):
                                    epd = alt.endpoint[ee]
                                    ep_types[(epd.bEndpointAddress & 0x0F, 1 if epd.bEndpointAddress & 0x80 else 0)] = epd.bmAttributes & 0x03
                    finally:
                        self._api.lib.libusb_free_config_descriptor(cfg_ptr)

                # Resolve clear human name via USB strings + Windows Registry + Interface Class
                cache_key = f"{bus_id}:{vid_pid}"
                usb_str = self._name_cache.get(cache_key, "")
                if not usb_str and bus_id not in self._attached:
                    h = ct.c_void_p()
                    if self._api.lib.libusb_open(dev_ptr, ct.byref(h)) == 0:
                        try:
                            mfg = self._read_string_ascii(h, dd.iManufacturer)
                            prod = self._read_string_ascii(h, dd.iProduct)
                            usb_str = f"{mfg} {prod}".strip() if prod else mfg
                        finally:
                            self._api.lib.libusb_close(h)
                    if usb_str:
                        self._name_cache[cache_key] = usb_str

                name, category = resolve_usb_device_identity(
                    int(dd.idVendor), int(dd.idProduct), "", ifaces, usb_str
                )

                with self._lock:
                    if bus_id in self._attached:
                        status = "in_use"
                    elif bus_id in self._shared:
                        status = "shared"
                    else:
                        status = "available"

                new_cache[bus_id] = {
                    "bus_id": bus_id,
                    "vid_pid": vid_pid,
                    "name": name,
                    "category": category,
                    "status": status,
                    "busnum": busnum,
                    "devnum": devnum,
                    "speed": speed,
                    "vid": int(dd.idVendor),
                    "pid": int(dd.idProduct),
                    "bcd_device": int(dd.bcdDevice),
                    "bDeviceClass": int(dd.bDeviceClass),
                    "bDeviceSubClass": int(dd.bDeviceSubClass),
                    "bDeviceProtocol": int(dd.bDeviceProtocol),
                    "bConfigurationValue": cfg_val,
                    "bNumConfigurations": int(dd.bNumConfigurations),
                    "interfaces": ifaces,
                    "ep_types": ep_types,
                }
                results.append({
                    "bus_id": bus_id,
                    "vid_pid": vid_pid,
                    "name": name,
                    "category": category,
                    "status": status,
                })
        finally:
            self._api.lib.libusb_free_device_list(dev_list, 1)

        with self._lock:
            self._cached_devs = new_cache
        return results

    def bind(self, bus_id: str) -> bool:
        """Mark device as explicitly shared via BhavyaWire (does not disturb other devices)."""
        if not self._cached_devs:
            self.list_devices()
        with self._lock:
            if bus_id not in self._cached_devs:
                _log.warning(f"BhavyaWire bind: device {bus_id} not found")
                return False
            self._shared.add(bus_id)
        _log.info(f"✅ BhavyaWire shared: {bus_id}")
        return True

    def unbind(self, bus_id: str) -> bool:
        """Unshare and release UsbDk handle so Windows regains native device control immediately."""
        with self._lock:
            self._shared.discard(bus_id)
            sess = self._attached.pop(bus_id, None)
        if sess:
            sess.close()
        _log.info(f"⏏️  BhavyaWire unshared: {bus_id}")
        return True

    def unbind_all(self):
        with self._lock:
            bus_ids = list(self._shared | set(self._attached.keys()))
        for b in bus_ids:
            self.unbind(b)

    def _open_libusb_device(self, bus_id: str):
        """Open physical libusb device matching bus_id (captures cleanly via UsbDk)."""
        dev_list = ct.POINTER(ct.c_void_p)()
        cnt = self._api.lib.libusb_get_device_list(self._ctx, ct.byref(dev_list))
        if cnt < 0:
            return None, None
        try:
            for i in range(cnt):
                dev_ptr = dev_list[i]
                if not dev_ptr:
                    break
                busnum = int(self._api.lib.libusb_get_bus_number(dev_ptr))
                devnum = int(self._api.lib.libusb_get_device_address(dev_ptr))
                ports_buf = (ct.c_ubyte * 8)()
                n_ports = self._api.lib.libusb_get_port_numbers(dev_ptr, ports_buf, 8)
                cur_bus_id = f"{busnum}-" + ".".join(str(ports_buf[k]) for k in range(n_ports)) if n_ports > 0 else f"{busnum}-{devnum}"
                if cur_bus_id == bus_id:
                    h = ct.c_void_p()
                    rc = self._api.lib.libusb_open(dev_ptr, ct.byref(h))
                    if rc != 0:
                        err = self._api.lib.libusb_strerror(rc).decode("utf-8", "replace")
                        _log.error(f"UsbDk/libusb_open({bus_id}) failed ({rc}): {err}")
                        return None, None
                    self._api.lib.libusb_ref_device(dev_ptr)
                    return dev_ptr, h
        finally:
            self._api.lib.libusb_free_device_list(dev_list, 1)
        return None, None

    def _accept_loop(self):
        while self._running and self._srv_sock:
            try:
                cli, addr = self._srv_sock.accept()
                cli.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                threading.Thread(
                    target=self._handle_client, args=(cli, addr), daemon=True, name="bw-srv-cli"
                ).start()
            except TimeoutError:
                continue
            except OSError:
                break

    def _handle_client(self, sock: socket.socket, addr):
        send_lock = threading.Lock()
        send_fn = lambda mt, pl: send_bw_frame(sock, mt, pl, lock=send_lock)
        active_bus_id = None
        active_sess: _ActiveUsbSession | None = None
        raw_dev_ptr = None
        rev_peer: _RevPeerSession | None = None

        try:
            sock.settimeout(30.0)
            while self._running:
                frame = recv_bw_frame(sock)
                if not frame:
                    break
                msg_type, payload = frame

                if msg_type == BW_PING:
                    send_bw_frame(sock, BW_PONG, payload, lock=send_lock, compress=False)

                elif msg_type == BW_REV_REGISTER:
                    try:
                        reg = json.loads(payload.decode("utf-8"))
                    except Exception:
                        reg = {}
                    peer_id = str(reg.get("peer_id", "")).strip()
                    secret = str(reg.get("secret", "")).strip()
                    if not peer_id or not secret:
                        send_bw_frame(
                            sock, BW_REV_REG_ACK,
                            json.dumps({"ok": False, "error": "invalid_registration"}).encode("utf-8"),
                            lock=send_lock, compress=False,
                        )
                        break
                    rev_peer = _RevPeerSession(peer_id, secret, sock, send_lock)
                    with self._rev_lock:
                        old_peer = self._rev_peers.get(peer_id)
                        self._rev_peers[peer_id] = rev_peer
                    if old_peer and old_peer is not rev_peer:
                        old_peer.close()
                    sock.settimeout(45.0)
                    send_bw_frame(
                        sock, BW_REV_REG_ACK,
                        json.dumps({"ok": True}).encode("utf-8"),
                        lock=send_lock, compress=False,
                    )
                    _log.info(f"📱 Reverse relay peer registered: {peer_id} from {addr[0]}")

                elif msg_type == BW_REV_DATA and rev_peer:
                    if len(payload) >= 4:
                        (chan_id,) = struct.unpack_from(">I", payload, 0)
                        rev_peer.on_peer_data(chan_id, payload[4:])

                elif msg_type == BW_REV_CLOSE and rev_peer:
                    if len(payload) >= 4:
                        (chan_id,) = struct.unpack_from(">I", payload, 0)
                        rev_peer.on_peer_close(chan_id)

                elif msg_type == BW_REV_CONNECT:
                    try:
                        req = json.loads(payload.decode("utf-8"))
                    except Exception:
                        req = {}
                    peer_id = str(req.get("peer_id", "")).strip()
                    secret = str(req.get("secret", "")).strip()
                    probe = bool(req.get("probe", False))
                    with self._rev_lock:
                        target = self._rev_peers.get(peer_id)
                    if not target or target.closed or not hmac.compare_digest(target.secret, secret):
                        send_bw_frame(
                            sock, BW_REV_CONNECT_ACK,
                            json.dumps({"ok": False, "error": "peer_offline_or_unauthorized"}).encode("utf-8"),
                            lock=send_lock, compress=False,
                        )
                        break
                    if probe:
                        send_bw_frame(
                            sock, BW_REV_CONNECT_ACK,
                            json.dumps({"ok": True}).encode("utf-8"),
                            lock=send_lock, compress=False,
                        )
                        break
                    chan_id = target.open_channel(sock)
                    if chan_id is None:
                        send_bw_frame(
                            sock, BW_REV_CONNECT_ACK,
                            json.dumps({"ok": False, "error": "channel_open_failed"}).encode("utf-8"),
                            lock=send_lock, compress=False,
                        )
                        break
                    if not send_bw_frame(
                        sock, BW_REV_CONNECT_ACK,
                        json.dumps({"ok": True}).encode("utf-8"),
                        lock=send_lock, compress=False,
                    ):
                        target.close_channel(chan_id, notify_peer=True)
                        break
                    sock.settimeout(None)
                    try:
                        while self._running and not target.closed:
                            chunk = sock.recv(65536)
                            if not chunk:
                                break
                            if not target.send_data(chan_id, chunk):
                                break
                    finally:
                        target.close_channel(chan_id, notify_peer=True)
                    break

                elif msg_type == BW_DEVLIST_REQ:
                    self.list_devices()
                    with self._lock:
                        shared_recs = [
                            self._cached_devs[b] for b in self._shared
                            if b in self._cached_devs and b not in self._attached
                        ]
                    body = struct.pack(">I", len(shared_recs)) + b"".join(
                        pack_usbip_device_record(d, include_interfaces=True) for d in shared_recs
                    )
                    send_fn(BW_DEVLIST_RESP, body)

                elif msg_type == BW_IMPORT_REQ:
                    bus_id = payload.split(b"\x00", 1)[0].decode("utf-8", "replace").strip()
                    self.list_devices()
                    with self._lock:
                        allowed = (bus_id in self._shared) and (bus_id not in self._attached)
                        info = dict(self._cached_devs.get(bus_id, {}))

                    if not allowed or not info:
                        send_fn(BW_IMPORT_RESP, struct.pack(">I", 1))
                        continue

                    if self._uapi and "_usbdk_id" in info:
                        redir = self._uapi.dll.UsbDk_StartRedirect(ct.byref(info["_usbdk_id"]))
                        if not redir or redir in (0, -1, 0xFFFFFFFFFFFFFFFF):
                            _log.error(f"UsbDk_StartRedirect({bus_id}) failed (err={ct.GetLastError()})")
                            send_fn(BW_IMPORT_RESP, struct.pack(">I", 1))
                            continue
                        active_sess = _ActiveUsbDkSession(self._uapi, redir, info, send_fn)
                    else:
                        raw_dev_ptr, handle = self._open_libusb_device(bus_id)
                        if not handle:
                            send_fn(BW_IMPORT_RESP, struct.pack(">I", 1))
                            continue
                        info["_raw_ptr"] = raw_dev_ptr
                        active_sess = _ActiveUsbSession(self._api, self._ctx, handle, info, send_fn)

                    with self._lock:
                        self._attached[bus_id] = active_sess
                    active_bus_id = bus_id

                    resp = struct.pack(">I", 0) + pack_usbip_device_record(info, include_interfaces=False)
                    send_fn(BW_IMPORT_RESP, resp)
                    _log.info(f"🔌 BhavyaWire client {addr[0]} attached {info['name']} ({bus_id})")

                elif msg_type == BW_URB_SUBMIT and active_sess:
                    active_sess.handle_submit(payload)

                elif msg_type == BW_URB_UNLINK and active_sess:
                    active_sess.handle_unlink(payload)

                elif msg_type == BW_DETACH:
                    break
        except Exception as e:
            _log.debug(f"BhavyaWire client session closed ({addr}): {e}")
        finally:
            if active_sess:
                active_sess.close()
            if raw_dev_ptr and self._api:
                try:
                    self._api.lib.libusb_unref_device(raw_dev_ptr)
                except Exception:
                    pass
            if active_bus_id:
                with self._lock:
                    # Unbind may have released this bus and allowed a new import.
                    if self._attached.get(active_bus_id) is active_sess:
                        self._attached.pop(active_bus_id, None)
            if rev_peer:
                with self._rev_lock:
                    if self._rev_peers.get(rev_peer.peer_id) is rev_peer:
                        self._rev_peers.pop(rev_peer.peer_id, None)
                rev_peer.close()
                _log.info(f"📱 Reverse relay peer disconnected: {rev_peer.peer_id}")
            try:
                sock.close()
            except Exception:
                pass


# ══════════════════════════════════════════════════════════════════════════════
# Client Side: Local USB/IP Loopback Bridge -> WHQL Attested usbip2_ude.sys
# ══════════════════════════════════════════════════════════════════════════════
class BhavyaWireTunnelBridge:
    """
    Runs a local loopback USB/IP TCP server on 127.0.0.1:<local_port> so local
    `usbip.exe` / `usbip2_ude.sys` speaks USB/IP locally while all network traffic
    flows over our custom BhavyaWire framed protocol (optionally via Cloudflare TCP).
    """

    def __init__(self, remote_host: str, remote_port: int = BHAVYAWIRE_PORT,
                 cf_path: str = "", usbip_cmd: str = ""):
        self.remote_host = remote_host.replace("https://", "").replace("http://", "").strip("/")
        self.remote_port = remote_port
        self.cf_path = cf_path
        self.usbip_cmd = usbip_cmd
        self.local_port = self._free_port()
        self._cf_proc: subprocess.Popen | None = None
        self._cf_port: int | None = None
        self._srv_sock: socket.socket | None = None
        self._running = False
        self._remote_sock: socket.socket | None = None
        self._remote_lock = threading.Lock()
        self._local_sock: socket.socket | None = None
        self._local_lock = threading.Lock()
        self._attached_bus_id: str | None = None
        self._pending_import_resp: queue.Queue = queue.Queue()
        self._pending_devlist_resp: queue.Queue = queue.Queue()

    @staticmethod
    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def _connect_remote(self) -> socket.socket | None:
        if "trycloudflare.com" in self.remote_host:
            if not self.cf_path:
                _log.error("cloudflared missing for remote BhavyaWire tunnel")
                return None
            self._cf_port = self._free_port()
            self._cf_proc = subprocess.Popen(
                [self.cf_path, "access", "tcp", "--hostname", self.remote_host,
                 "--url", f"localhost:{self._cf_port}"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW
            )
            for _ in range(24):
                if self._cf_proc.poll() is not None:
                    return None
                try:
                    s = socket.create_connection(("127.0.0.1", self._cf_port), timeout=2)
                    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    return s
                except OSError:
                    time.sleep(0.4)
            return None
        try:
            s = socket.create_connection((self.remote_host, self.remote_port), timeout=8)
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return s
        except OSError as e:
            _log.error(f"BhavyaWire remote connect error ({self.remote_host}:{self.remote_port}): {e}")
            return None

    def start(self) -> bool:
        self._remote_sock = self._connect_remote()
        if not self._remote_sock:
            self.stop()
            return False
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", self.local_port))
            srv.listen(8)
            srv.settimeout(1.0)
            self._srv_sock = srv
            self._running = True
            threading.Thread(target=self._remote_read_loop, daemon=True, name="bw-cli-rem").start()
            threading.Thread(target=self._heartbeat_loop, daemon=True, name="bw-cli-hb").start()
            threading.Thread(target=self._local_accept_loop, daemon=True, name="bw-cli-acc").start()
            return True
        except Exception as e:
            _log.error(f"BhavyaWire bridge start failed: {e}")
            self.stop()
            return False

    def alive(self) -> bool:
        if not self._running or not self._remote_sock:
            return False
        if self._cf_proc and self._cf_proc.poll() is not None:
            return False
        return True

    def stop(self):
        self._running = False
        if self._remote_sock:
            try:
                send_bw_frame(self._remote_sock, BW_DETACH, b"", lock=self._remote_lock, compress=False)
                self._remote_sock.close()
            except Exception:
                pass
            self._remote_sock = None
        for s in (self._local_sock, self._srv_sock):
            if s:
                try:
                    s.close()
                except Exception:
                    pass
        self._local_sock = None
        self._srv_sock = None
        if self._cf_proc and self._cf_proc.poll() is None:
            try:
                self._cf_proc.kill()
            except Exception:
                pass
            self._cf_proc = None

    def _heartbeat_loop(self):
        while self._running and self._remote_sock:
            time.sleep(5)
            if not self._running or not self._remote_sock:
                break
            if not send_bw_frame(self._remote_sock, BW_PING, b"hb", lock=self._remote_lock, compress=False):
                _log.warning("BhavyaWire heartbeat lost")
                self._running = False
                break

    def _remote_read_loop(self):
        try:
            self._remote_sock.settimeout(25.0)
            while self._running and self._remote_sock:
                frame = recv_bw_frame(self._remote_sock)
                if not frame:
                    break
                msg_type, payload = frame
                if msg_type == BW_PONG:
                    continue
                elif msg_type == BW_DEVLIST_RESP:
                    self._pending_devlist_resp.put(payload)
                elif msg_type == BW_IMPORT_RESP:
                    self._pending_import_resp.put(payload)
                elif msg_type in (BW_URB_RET, BW_URB_UNLINK_RET) and self._local_sock:
                    with self._local_lock:
                        try:
                            self._local_sock.sendall(payload)
                        except OSError:
                            break
        except Exception:
            pass
        finally:
            self._running = False

    def _local_accept_loop(self):
        while self._running and self._srv_sock:
            try:
                cli, _ = self._srv_sock.accept()
                cli.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                threading.Thread(
                    target=self._handle_local_usbip, args=(cli,), daemon=True, name="bw-cli-loc"
                ).start()
            except TimeoutError:
                continue
            except OSError:
                break

    def _handle_local_usbip(self, sock: socket.socket):
        try:
            hdr = recv_exact(sock, _OP_HDR.size)
            if not hdr:
                sock.close()
                return
            ver, op, _status = _OP_HDR.unpack(hdr)

            if op == OP_REQ_DEVLIST:
                send_bw_frame(self._remote_sock, BW_DEVLIST_REQ, b"", lock=self._remote_lock, compress=False)
                body = self._pending_devlist_resp.get(timeout=10)
                sock.sendall(_OP_HDR.pack(USBIP_VERSION, OP_REP_DEVLIST, 0) + body)
                sock.close()
                return

            if op == OP_REQ_IMPORT:
                bus_raw = recv_exact(sock, 32)
                if not bus_raw:
                    sock.close()
                    return
                send_bw_frame(self._remote_sock, BW_IMPORT_REQ, bus_raw, lock=self._remote_lock, compress=False)
                resp = self._pending_import_resp.get(timeout=12)
                (imp_status,) = struct.unpack_from(">I", resp, 0)
                if imp_status != 0 or len(resp) < 4 + _USBIP_DEV_HEAD.size:
                    sock.sendall(_OP_HDR.pack(USBIP_VERSION, OP_REP_IMPORT, imp_status or 1))
                    sock.close()
                    return
                self._attached_bus_id = bus_raw.split(b"\x00", 1)[0].decode("utf-8", "replace")
                self._local_sock = sock
                sock.sendall(_OP_HDR.pack(USBIP_VERSION, OP_REP_IMPORT, 0) + resp[4:4 + _USBIP_DEV_HEAD.size])
                self._pump_local_urbs(sock)
        except Exception as e:
            _log.debug(f"Local USB/IP bridge error: {e}")
        finally:
            if self._local_sock is sock:
                self._local_sock = None
            try:
                sock.close()
            except Exception:
                pass

    def _pump_local_urbs(self, sock: socket.socket):
        """Forward USBIP_CMD_SUBMIT / USBIP_CMD_UNLINK from usbip2_ude.sys -> BhavyaWire."""
        while self._running and self._remote_sock:
            hdr48 = recv_exact(sock, 48)
            if not hdr48:
                break
            cmd, seqnum, devid, direction, ep = _USBIP_BASIC.unpack_from(hdr48, 0)
            if cmd == USBIP_CMD_SUBMIT:
                t_flags, buf_len, start_frame, num_pkts, interval, setup = _USBIP_CMD_SUB.unpack_from(hdr48, 20)
                extra = b""
                if direction == 0 and buf_len > 0:
                    data = recv_exact(sock, buf_len)
                    if data is None:
                        break
                    extra += data
                if num_pkts > 0 and ep != 0:
                    iso = recv_exact(sock, num_pkts * 16)
                    if iso is None:
                        break
                    extra += iso
                if not send_bw_frame(self._remote_sock, BW_URB_SUBMIT, hdr48 + extra, lock=self._remote_lock):
                    break
            elif cmd == USBIP_CMD_UNLINK:
                if not send_bw_frame(self._remote_sock, BW_URB_UNLINK, hdr48, lock=self._remote_lock, compress=False):
                    break
            else:
                break


class _RevPeerSession:
    """Multiplexes reverse USB/IP client streams over one registered peer tunnel."""

    def __init__(self, peer_id: str, secret: str, sock: socket.socket, send_lock: threading.Lock):
        self.peer_id = peer_id
        self.secret = secret
        self.sock = sock
        self.send_lock = send_lock
        self.chan_lock = threading.Lock()
        self.channels: dict[int, socket.socket] = {}
        self.next_chan_id = 1
        self.closed = False

    def open_channel(self, client_sock: socket.socket) -> int | None:
        with self.chan_lock:
            if self.closed:
                return None
            chan_id = self.next_chan_id
            self.next_chan_id += 1
            self.channels[chan_id] = client_sock
        if not send_bw_frame(self.sock, BW_REV_OPEN, struct.pack(">I", chan_id),
                             lock=self.send_lock, compress=False):
            with self.chan_lock:
                self.channels.pop(chan_id, None)
            return None
        return chan_id

    def send_data(self, chan_id: int, data: bytes) -> bool:
        if self.closed:
            return False
        return send_bw_frame(self.sock, BW_REV_DATA, struct.pack(">I", chan_id) + data,
                             lock=self.send_lock, compress=False)

    def close_channel(self, chan_id: int, notify_peer: bool = True):
        with self.chan_lock:
            cli_sock = self.channels.pop(chan_id, None)
        if cli_sock is not None:
            try:
                cli_sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                cli_sock.close()
            except Exception:
                pass
        if notify_peer and not self.closed:
            send_bw_frame(self.sock, BW_REV_CLOSE, struct.pack(">I", chan_id),
                          lock=self.send_lock, compress=False)

    def on_peer_data(self, chan_id: int, data: bytes):
        with self.chan_lock:
            cli_sock = self.channels.get(chan_id)
        if cli_sock is None:
            return
        try:
            cli_sock.sendall(data)
        except OSError:
            self.close_channel(chan_id, notify_peer=True)

    def on_peer_close(self, chan_id: int):
        self.close_channel(chan_id, notify_peer=False)

    def close(self):
        if self.closed:
            return
        self.closed = True
        with self.chan_lock:
            socks = list(self.channels.values())
            self.channels.clear()
        for cli_sock in socks:
            try:
                cli_sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                cli_sock.close()
            except Exception:
                pass
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


class AndroidRelayBridge:
    """
    Client-side local USB/IP TCP bridge for Android devices connected via a PC's
    BhavyaWire reverse relay. Presents 127.0.0.1:<local_port> to usbip.exe and
    tunnels raw USB/IP traffic over BW_REV_CONNECT to BhavyaUsbManager.
    """

    def __init__(self, remote_host: str, peer_id: str, secret: str,
                 remote_port: int = BHAVYAWIRE_PORT, cf_path: str = ""):
        self.remote_host = remote_host.replace("https://", "").replace("http://", "").strip("/")
        self.peer_id = peer_id
        self.secret = secret
        self.remote_port = remote_port
        self.cf_path = cf_path
        self.local_port = BhavyaWireTunnelBridge._free_port()
        self._cf_proc: subprocess.Popen | None = None
        self._cf_port: int | None = None
        self._srv_sock: socket.socket | None = None
        self._running = False
        self._conns_lock = threading.Lock()
        self._conns: set[socket.socket] = set()

    def _ensure_cf_proxy(self) -> bool:
        if "trycloudflare.com" not in self.remote_host:
            return True
        if self._cf_proc and self._cf_proc.poll() is None and self._cf_port:
            return True
        if not self.cf_path:
            _log.error("cloudflared missing for remote Android relay tunnel")
            return False
        self._cf_port = BhavyaWireTunnelBridge._free_port()
        self._cf_proc = subprocess.Popen(
            [self.cf_path, "access", "tcp", "--hostname", self.remote_host,
             "--url", f"localhost:{self._cf_port}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW,
        )
        for _ in range(24):
            if self._cf_proc.poll() is not None:
                return False
            try:
                with socket.create_connection(("127.0.0.1", self._cf_port), timeout=2):
                    return True
            except OSError:
                time.sleep(0.4)
        return False

    def _open_remote_channel(self, probe: bool = False) -> socket.socket | None:
        host, port = (
            ("127.0.0.1", self._cf_port)
            if "trycloudflare.com" in self.remote_host
            else (self.remote_host, self.remote_port)
        )
        if not port:
            return None
        s: socket.socket | None = None
        try:
            s = socket.create_connection((host, port), timeout=8)
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            req = json.dumps({"peer_id": self.peer_id, "secret": self.secret, "probe": probe}).encode("utf-8")
            if not send_bw_frame(s, BW_REV_CONNECT, req, compress=False):
                s.close()
                return None
            resp = recv_bw_frame(s)
            if not resp or resp[0] != BW_REV_CONNECT_ACK:
                s.close()
                return None
            ack = json.loads(resp[1].decode("utf-8"))
            if not ack.get("ok"):
                _log.error(f"Android relay rejected: {ack.get('error', 'unknown')}")
                s.close()
                return None
            s.settimeout(None)
            return s
        except Exception as e:
            _log.debug(f"Android relay channel connect error: {e}")
            if s:
                try:
                    s.close()
                except Exception:
                    pass
            return None

    def start(self) -> bool:
        if not self._ensure_cf_proxy():
            self.stop()
            return False
        probe_sock = self._open_remote_channel(probe=True)
        if not probe_sock:
            self.stop()
            return False
        try:
            probe_sock.close()
        except Exception:
            pass
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", self.local_port))
            srv.listen(8)
            srv.settimeout(1.0)
            self._srv_sock = srv
            self._running = True
            threading.Thread(target=self._accept_loop, daemon=True, name="ar-cli-acc").start()
            return True
        except Exception as e:
            _log.error(f"AndroidRelayBridge start failed: {e}")
            self.stop()
            return False

    def alive(self) -> bool:
        if not self._running or not self._srv_sock:
            return False
        if self._cf_proc and self._cf_proc.poll() is not None:
            return False
        return True

    def stop(self):
        self._running = False
        if self._srv_sock:
            try:
                self._srv_sock.close()
            except Exception:
                pass
            self._srv_sock = None
        with self._conns_lock:
            socks = list(self._conns)
            self._conns.clear()
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                s.close()
            except Exception:
                pass
        if self._cf_proc and self._cf_proc.poll() is None:
            try:
                self._cf_proc.kill()
            except Exception:
                pass
            self._cf_proc = None

    def _accept_loop(self):
        while self._running and self._srv_sock:
            try:
                cli_sock, _ = self._srv_sock.accept()
                cli_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                threading.Thread(
                    target=self._bridge_conn, args=(cli_sock,), daemon=True, name="ar-cli-pipe"
                ).start()
            except TimeoutError:
                continue
            except OSError:
                break

    def _track(self, s: socket.socket):
        with self._conns_lock:
            self._conns.add(s)

    def _untrack(self, s: socket.socket):
        with self._conns_lock:
            self._conns.discard(s)
        try:
            s.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            s.close()
        except Exception:
            pass

    def _bridge_conn(self, cli_sock: socket.socket):
        self._track(cli_sock)
        rem_sock = self._open_remote_channel(probe=False)
        if not rem_sock:
            self._untrack(cli_sock)
            return
        self._track(rem_sock)

        def _pump(src: socket.socket, dst: socket.socket):
            try:
                while self._running:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
            except OSError:
                pass
            finally:
                self._untrack(src)
                self._untrack(dst)

        t1 = threading.Thread(target=_pump, args=(cli_sock, rem_sock), daemon=True, name="ar-c2r")
        t2 = threading.Thread(target=_pump, args=(rem_sock, cli_sock), daemon=True, name="ar-r2c")
        t1.start()
        t2.start()
        t1.join()
        t2.join()
