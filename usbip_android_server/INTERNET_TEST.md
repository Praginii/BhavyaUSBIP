# BhavyaUSBIP 1.1.1 internet transfer check

17 December 2026 · Android 16 emulator (API 36, x86-64) · Windows

Two independent sessions passed. Each started a new Cloudflare Quick Tunnel in the Android app process. Windows used the cloudflared executable bundled with the agent, with the same access tcp arguments, and the installed USB/IP client. ADB launched the test and returned its status. It did not forward the data connection.

| Check | First session | Second session |
|---|---:|---:|
| Android DNS resolved | Yes | Yes |
| Windows usbip.exe list exit code | 0 | 0 |
| USB/IP submit requests | 32 | 32 |
| Windows to Android | 1,048,576 bytes | 1,048,576 bytes |
| Android to Windows | 1,048,576 bytes | 1,048,576 bytes |
| Import and transfer duration | 13.14 s | 15.01 s |
| SHA-256 match | Yes | Yes |

Random payload digests for the first and second sessions, respectively

~~~text
7c53583f3b35c28e4492b030b63b4b3c7eb9d246164d81ee7afc153419501c05
faf31849449832860dbf386395a8e1992dd81009057f06d1ff894a4c3588f169
~~~

The Android test APK supplies an in-memory echo device to the app's USB/IP server. Windows runs usbip.exe for discovery and tool/internet_test.py for import, write, read and byte comparison. Both ends were on the same physical PC and connected through the public tunnel. The test used a debug build from the same source as the release. No Firebase sign-in, physical OTG device, Windows kernel attachment, scanner driver or separate carrier network was exercised.

Fresh hostnames resolved during these tests. The earlier external DNS failure was not reproduced. The app now retries missing DNS records with a new hostname after about one minute and alternates HTTP/2 with automatic transport selection. The tests do not establish continuous Cloudflare availability.

See README.md for reproduction instructions.
