# BhavyaUSBIP

Remote USB sharing over **LAN & Internet** for Windows with real-time device sync, Cloudflare Tunneling, and a Web Control Dashboard.

- **Latest Release (`v5.6.2`):** [Download BhavyaUSBIP_Setup_v5.6.2.exe](https://github.com/Praginii/BhavyaUSBIP/releases/download/v5.6.2/BhavyaUSBIP_Setup_v5.6.2.exe) | [Android APK (`v1.1.3`)](https://github.com/Praginii/BhavyaUSBIP/releases/download/v5.6.2/BhavyaUSBIP-Android-1.1.3.apk) ([Release Notes](https://github.com/Praginii/BhavyaUSBIP/releases/tag/v5.6.2))
- **Web Dashboard:** https://usbip-c0060.web.app (Mirror: https://praginii.github.io/BhavyaUSBIP/)
- **User Manual (Hindi):** https://usbip-c0060.web.app/manual.html
- **Security Policy:** [SECURITY.md](SECURITY.md)

---

## Key Features (`v5.6.2` + Android `1.1.3`)

- **BhavyaWire Custom Engine (Default):** Direct `UsbDk` (`UsbDkHelper.dll`) + `libusb` low-latency USB transport over an encrypted/compressed tunnel bridge (TCP port `3245`), set as the default engine on fresh installs alongside USB/IP fallback (`usbipd-win` / `usbip`).
- **Live USB Hot-Plug & Real-Time Sync:** Instant USB device plug/unplug detection on Windows (`WM_DEVICECHANGE`) synced over Firebase Realtime Database SSE streams to Server, Client, and Web Dashboard.
- **Smart Device Naming & Categories:** Clear human-readable device names and category icons (Biometric scanners, Printers, Cameras, Storage, Smartcards) via Windows Registry lookup.
- **Android USB Host Server (`v1.1.3` PC-Tunnel Relay):** Connects directly through the selected Windows PC Server's active BhavyaWire tunnel (`cloudflared access tcp` or LAN `:3245`) with zero Quick-Tunnel DNS wait, letting any signed-in Windows client attach shared Android USB devices over LAN or Internet.
- **Explicit Manual Control:** Devices are only shared or attached when explicitly triggered via **Send to client** or **Connect**.
- **All-in-One Offline Installer (~98 MB):** Bundles the desktop app, `cloudflared.exe`, `UsbDk_x64.msi`, `libusb-1.0.dll`, `usbipd-win.msi`, and `usbip_installer.exe`.

---

## Repository Structure

```text
.
├── UsbipServerAgent/        # Windows Desktop App (Python, CustomTkinter, BhavyaWire / USB-IP)
│   ├── main.py              # Main GUI, Server/Client loops, Live Sync, Auto-Updater
│   ├── bhavya_engine.py     # Custom BhavyaWire UsbDk / libusb transport & device resolver
│   ├── BhavyaUSBIP.spec     # PyInstaller build configuration
│   └── setup.iss            # Inno Setup 6 offline installer script
├── usbip_dashboard/         # Flutter Web Dashboard & Admin Update Manager
│   ├── lib/                 # Flutter UI, Firebase RTDB controls, download helpers
│   ├── web/                 # Web assets, manual.html, version.json
│   └── firebase.json        # Firebase Hosting, RTDB, and Firestore configuration
└── usbip_android_server/    # Android USB-IP Server module (Flutter + JNI/Java)
```

---

## Building from Source

### 1. Windows Desktop App & Offline Installer (`UsbipServerAgent/`)
Requires Python 3.12+, PyInstaller, Inno Setup 6 (`ISCC.exe`), plus offline prerequisites in `UsbipServerAgent/prereqs/` (`UsbDk_x64.msi`, `usbipd-win.msi`, `usbip_installer.exe`, `libusb-1.0.dll`) and `UsbipServerAgent/cloudflared.exe`:

```powershell
cd UsbipServerAgent
python -m PyInstaller BhavyaUSBIP.spec --noconfirm
& "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe" setup.iss
```

Output installer is generated at `UsbipServerAgent/Output/BhavyaUSBIP_Setup_v5.6.2.exe`.

### 2. Flutter Web Dashboard (`usbip_dashboard/`)
Requires Flutter SDK and Firebase CLI:

```powershell
cd usbip_dashboard
flutter build web --release --no-tree-shake-icons --no-wasm-dry-run
firebase deploy --only hosting --project usbip-c0060
```
