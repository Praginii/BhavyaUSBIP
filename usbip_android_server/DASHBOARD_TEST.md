# Dashboard to Windows USB/IP verification

17 December 2026 • Android 16 emulator • Windows • local Firebase project demo-bhavya

The Android instrumentation, dashboard and Windows agent signed in to the loopback Firebase Auth emulator. The Realtime Database emulator loaded the project's database rules. No production account or production database was used. The USB/IP traffic passed through a real temporary Cloudflare tunnel.

The Android emulator clock was about 124 seconds behind the Windows clock. This initially caused the 60-second freshness check to reject Connect. Android now retains the dashboard command timestamp and uses server time for age checks. It samples the HTTP Date header when present and the server timestamp returned by the database heartbeat write.

| Observation | First successful run | Repeat |
|---|---|---|
| Dashboard command | Connect | Connect |
| Android acknowledgment | done | done |
| Windows usbip port | 1 | 1 |
| Present PnP device | OK, USBDevice, Bhavya USB Test | OK, USBDevice, Bhavya USB Test |
| USB control transfers | 24 | 22 |
| Dashboard Disconnect | done | done |
| Windows device and USB/IP port removed | Yes | Yes |
| Database after disconnect | First sample still in_use | Waited for available and empty holder |
| Dashboard returned to Connect | Yes | Yes |

The Windows agent's Python login, polling loop and USB/IP client ran without the desktop GUI. The test used the installed Windows USB/IP host controller and command-line client. On Android, instrumentation supplied a simulated WinUSB device with USB ID 1209:B711, a local Firebase configuration and a test registration loop. It used the application Firebase client, command handler, tunnel and USB/IP server. The test did not exercise a physical scanner, OTG permissions, the complete production foreground service, the Windows desktop GUI or BhavyaWire.

## Repeat on a test machine

1. From usbip_dashboard run `firebase emulators:start --project demo-bhavya --only auth,database --config firebase.local.json`. Use a fresh local instance. Create the emulator-only Auth account used in tool/local_dashboard.dart through the local Auth emulator. Never reuse these test credentials on a real service.
2. Build the local web target with `flutter build web --target tool/local_dashboard.dart --output build/local-web --no-tree-shake-icons --no-wasm-dry-run`.
3. Follow README.md to build and install the Android debug app and instrumentation APK on the emulator. Port 19099 is used for Auth and 19000 for RTDB. Only the debug manifest permits HTTP to the Android emulator's host alias.
4. From usbip_android_server run `python tool/dashboard_test.py emulator-5580` with the Windows agent dependencies, Playwright Chromium, cloudflared and Windows USB/IP installed. This imports a synthetic device into the Windows kernel. Use a dedicated test system. The harness removes only the test computer node and detaches the test device.
5. Stop the isolated emulators. The release APK uses the normal Firebase configuration and contains no synthetic device.

