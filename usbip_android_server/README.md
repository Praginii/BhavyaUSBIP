# BhavyaUSBIP for Android

The phone hosts USB devices through Android USB Host and the existing Windows agent's standard USB/IP client. Firebase Authentication and Realtime Database handle account access, discovery and commands. LAN mode sends device traffic directly to the phone on TCP 3240. Internet mode uses an outbound Cloudflare Quick Tunnel and the existing Windows cloudflared client. The Windows server engine setting can remain on BhavyaWire.

## Connect a device

1. Both devices need internet for Firebase. Install the Windows agent with its USB/IP driver and bundled cloudflared.exe. For LAN mode, connect both devices to the same trusted network and turn off Wi-Fi client isolation.
2. Open the Windows agent and sign in. Sign in to the same account on the phone. If needed, refresh the PC list after the next Windows heartbeat.
3. Select **Internet via Cloudflare** for different networks, or select a reachable phone IP for direct LAN access. Verify the Windows computer and tap **Start server**. Allow notifications. In internet mode, wait for **Cloudflare connected** before attempting to connect.
4. Plug in the USB device using an OTG adapter or powered hub. Tap **Share** and grant the Android USB permission. Only approved devices appear remotely.
5. Select the phone in the Windows client or web dashboard and click **Connect**. Confirm that the device appears in Windows Device Manager and test it in the intended application.
6. Use **Disconnect** before unplugging. This pauses the export. **Connect** resumes it. **Stop sharing** on the phone removes approval and closes the device connection. **Stop server** closes all connections and clears the published device list.

## Internet mode

The phone binds USB/IP to a random loopback port. Its packaged cloudflared tries HTTP/2 first and alternates with automatic transport selection on restart. The app waits for registration and DNS, then publishes the temporary HTTPS address in tunnel_address and leaves local_ip empty so the existing Windows agent starts its cloudflared access tcp client. No router port forwarding is needed. If a hostname fails to resolve, the server stays offline and retries with a fresh tunnel after roughly one minute. Cloudflare Quick Tunnels are temporary and have no availability guarantee. After a tunnel change, reconnect from Windows if necessary.

Cloudflare relays the traffic and terminates the transport encryption. Internet mode restricts USB/IP imports with a random per-share identifier in the Firebase bus_id field and returns an empty USB/IP device list. Selecting a PC targets commands and monitors its heartbeat. It cannot authenticate a physical PC through a shared Cloudflare proxy. Anyone with both the tunnel URL and device identifier can import a shared device. Protect account access, device IDs, logs and screenshots. Stop sharing to invalidate the identifier. Use LAN if this trust model is unsuitable.

## LAN mode

The phone approves a single Windows PC by the IP that its agent publishes. If the address changes, refresh and start again. A routed private network or VPN works only when the Windows source address matches the advertised PC address. USB/IP itself has no encryption or cryptographic peer authentication. Never forward port 3240 to the public internet.

## Behavior and limitations

- The Android app uses the existing email/password account. Credentials and refresh tokens stay in memory. A process restart requires sign-in and new device approval.
- The foreground service stops if the PC goes offline, its address changes, the selected phone interface disappears, access is denied or Firebase sync fails for a minute. After an abrupt termination the existing dashboard and Windows heartbeat logic marks the phone stale.
- The device must be exposed by Android's USB Host API. Control, bulk and interrupt transfers are supported. Isochronous streams, including many audio/video devices, are unsupported. A Windows driver for the actual device is still required.
- USB device IDs change on replug. Grant access again. Use a powered hub if a device draws more power than the phone supplies.
- Server records live at users/{uid}/computers/android_{installationUUID}. The engine is usbip. Device records contain bus_id, vid_pid, status, allowed_client_id and allowed_client_name. A pending connect or disconnect is acknowledged with command_status and target_client_id. The older dashboard can omit the target. The phone fills in the locally approved PC. Conditional writes preserve concurrent Windows updates.

## Build and verify

Use Flutter, Android Studio's bundled JDK, Android NDK 28.2.13676358 and CMake 3.22.1. Run these commands from usbip_android_server in PowerShell.

~~~powershell
python tool/cloudflared.py
flutter pub get
flutter analyze
flutter test
javac -d build/protocol -sourcepath android/app/src/main/java tool/ProtocolTest.java
java -cp build/protocol ProtocolTest
flutter build apk --release
~~~

The packaging script installs cloudflared 2026.12.0 from Termux for ARM64, ARM32 and x86-64, checking pinned package SHA-256 hashes. The native executables are ignored by Git. Run the script on a clean checkout to include them. The upstream Apache 2.0 license is in assets/cloudflared-LICENSE.txt.

The loopback protocol test simulates a USB device and runs on an ephemeral port. It does not exercise USB hardware. The APK is written to build/app/outputs/flutter-apk/app-release.apk. The repository uses the debug signing key for local testing. Configure your own release key before distributing.

For a LAN check, try connecting from a second IP and confirm it cannot import the approved device. For internet mode, test on independent networks and verify that a raw device list is empty. Then verify disconnect, reconnect, stop sharing, unplug, background operation and account revocation on the test account. Inspect the Firebase record and Windows Device Manager after each step.

## Internet transfer test on Windows

Use an isolated emulator with internet access and an installed Windows USB/IP client. Build and install the debug app and its separate instrumentation APK. Replace emulator-5580 with the test emulator's serial.

~~~powershell
Push-Location android
.\gradlew.bat :app:assembleDebug :app:assembleDebugAndroidTest
Pop-Location
adb -s emulator-5580 install -r build/app/outputs/apk/debug/app-debug.apk
adb -s emulator-5580 install -r build/app/outputs/apk/androidTest/debug/app-debug-androidTest.apk
python tool/internet_test.py emulator-5580
~~~

The test runs the Android server and its bundled connector in the app process, using an in-memory USB echo endpoint. It starts the Windows agent's cloudflared executable, runs usbip.exe list, then checks USB/IP import and 16 write/read pairs of 64 KiB with SHA-256. ADB controls instrumentation only. There is no ADB forwarding of data. This exercises the internet transport without signing in to Firebase or attaching a device to the Windows kernel. The instrumentation code is excluded from the distributed APK.
