import 'dart:js_interop';
import 'package:flutter/material.dart';
import 'package:firebase_core/firebase_core.dart';
import 'package:firebase_database/firebase_database.dart';

@JS('window.open')
external void _jsWindowOpen(JSString url, JSString target);

class WebUtils {
  /// Opens any URL in a new browser tab
  static void openUrl(String url) {
    if (url.isEmpty) return;
    try {
      _jsWindowOpen(url.toJS, '_blank'.toJS);
    } catch (_) {}
  }

  /// Opens the user manual hosted on Firebase Hosting
  static void openManual() {
    openUrl('manual.html');
  }

  /// Opens GitHub Issue chooser for reporting bugs or requesting features
  static void openBugReport() {
    openUrl('https://github.com/Praginii/BhavyaUSBIP/issues/new/choose');
  }

  /// Fetches the latest app download URL from Firebase RTDB (converted to direct GDrive download if applicable)
  static Future<Map<String, String>> getLatestAppInfo() async {
    try {
      final snapshot = await FirebaseDatabase.instanceFor(
        app: Firebase.app(),
        databaseURL: Firebase.app().options.databaseURL,
      ).ref('latest_update').get();
      if (snapshot.exists && snapshot.value is Map) {
        final data = Map<String, dynamic>.from(snapshot.value as Map);
        final rawUrl = data['download_url']?.toString() ?? '';
        final version = data['version']?.toString() ?? '5.6.2';
        final notes = data['notes']?.toString() ?? '';
        String directUrl = rawUrl;

        // Convert Google Drive share link to direct download link
        final reg1 = RegExp(r'drive\.google\.com\/file\/d\/([a-zA-Z0-9_-]+)');
        final match1 = reg1.firstMatch(rawUrl);
        if (match1 != null) {
          directUrl = 'https://drive.google.com/uc?export=download&id=${match1.group(1)}';
        } else {
          final reg2 = RegExp(r'drive\.google\.com\/open\?id=([a-zA-Z0-9_-]+)');
          final match2 = reg2.firstMatch(rawUrl);
          if (match2 != null) {
            directUrl = 'https://drive.google.com/uc?export=download&id=${match2.group(1)}';
          }
        }

        return {
          'version': version,
          'download_url': directUrl.isNotEmpty ? directUrl : rawUrl,
          'raw_url': rawUrl,
          'notes': notes,
        };
      }
    } catch (_) {}
    return {
      'version': '5.6.2',
      'download_url': 'https://github.com/Praginii/BhavyaUSBIP/releases/download/v5.6.2/BhavyaUSBIP_Setup_v5.6.2.exe',
      'raw_url': 'https://github.com/Praginii/BhavyaUSBIP/releases/download/v5.6.2/BhavyaUSBIP_Setup_v5.6.2.exe',
      'notes': 'v5.6.2: BhavyaWire Reverse-Relay for Android (No Cloudflare DNS wait) + UsbDk Low Latency + Live Sync',
    };
  }

  /// Trigger download of the app directly
  static Future<void> downloadApp() async {
    final info = await getLatestAppInfo();
    final url = info['download_url'] ?? '';
    if (url.isNotEmpty) {
      openUrl(url);
    }
  }

  /// Show a modern download / manual dialog
  static void showDownloadDialog(BuildContext context) async {
    final info = await getLatestAppInfo();
    if (!context.mounted) return;

    showDialog(
      context: context,
      builder: (ctx) => AlertDialog(
        backgroundColor: const Color(0xFF1E293B),
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(20)),
        title: Row(
          children: [
            Container(
              padding: const EdgeInsets.all(8),
              decoration: BoxDecoration(
                color: const Color(0xFF6366F1).withValues(alpha: 0.15),
                borderRadius: BorderRadius.circular(10),
              ),
              child: const Icon(Icons.download_rounded, color: Color(0xFF818CF8), size: 24),
            ),
            const SizedBox(width: 12),
            const Text(
              'Download BhavyaUSBIP',
              style: TextStyle(color: Colors.white, fontWeight: FontWeight.bold, fontSize: 18),
            ),
          ],
        ),
        content: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Container(
              padding: const EdgeInsets.all(12),
              decoration: BoxDecoration(
                color: Colors.white.withValues(alpha: 0.04),
                borderRadius: BorderRadius.circular(12),
                border: Border.all(color: Colors.white.withValues(alpha: 0.08)),
              ),
              child: Row(
                children: [
                  const Icon(Icons.laptop_windows_rounded, color: Colors.blueAccent, size: 28),
                  const SizedBox(width: 12),
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          'Windows Client & Server Setup (v${info['version']})',
                          style: const TextStyle(color: Colors.white, fontWeight: FontWeight.bold, fontSize: 13),
                        ),
                        const SizedBox(height: 2),
                        const Text(
                          'Windows 10 / 11 (64-bit) • ~98 MB (Full Offline Setup + BhavyaWire UsbDk)',
                          style: TextStyle(color: Colors.white54, fontSize: 11),
                        ),
                      ],
                    ),
                  ),
                ],
              ),
            ),
            const SizedBox(height: 14),
            const Text(
              'Install with Administrator privileges to enable real-time USB sharing over LAN & Internet.',
              style: TextStyle(color: Colors.white70, fontSize: 12),
            ),
            const SizedBox(height: 14),
            Row(
              children: [
                Expanded(
                  child: ElevatedButton.icon(
                    onPressed: () {
                      Navigator.pop(ctx);
                      openManual();
                    },
                    icon: const Icon(Icons.menu_book_rounded, size: 16),
                    label: const Text('User Manual (हिंदी)'),
                    style: ElevatedButton.styleFrom(
                      backgroundColor: Colors.white.withValues(alpha: 0.08),
                      foregroundColor: Colors.white,
                      shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
                      padding: const EdgeInsets.symmetric(vertical: 12),
                    ),
                  ),
                ),
                const SizedBox(width: 8),
                Expanded(
                  child: ElevatedButton.icon(
                    onPressed: () {
                      Navigator.pop(ctx);
                      openBugReport();
                    },
                    icon: const Icon(Icons.bug_report_outlined, size: 16),
                    label: const Text('Report Bug'),
                    style: ElevatedButton.styleFrom(
                      backgroundColor: Colors.white.withValues(alpha: 0.08),
                      foregroundColor: Colors.white70,
                      shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
                      padding: const EdgeInsets.symmetric(vertical: 12),
                    ),
                  ),
                ),
              ],
            ),
          ],
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(ctx),
            child: const Text('Close', style: TextStyle(color: Colors.white54)),
          ),
          OutlinedButton.icon(
            onPressed: () {
              Navigator.pop(ctx);
              openUrl('https://github.com/Praginii/BhavyaUSBIP/releases/download/v5.6.2/BhavyaUSBIP-Android-1.1.3.apk');
            },
            icon: const Icon(Icons.android_rounded, size: 18),
            label: const Text('Android APK'),
            style: OutlinedButton.styleFrom(
              foregroundColor: const Color(0xFF34D399),
              side: const BorderSide(color: Color(0xFF34D399)),
              shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
              padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
            ),
          ),
          ElevatedButton.icon(
            onPressed: () {
              Navigator.pop(ctx);
              openUrl(info['download_url'] ?? '');
            },
            icon: const Icon(Icons.file_download_rounded, size: 18),
            label: const Text('Download .EXE'),
            style: ElevatedButton.styleFrom(
              backgroundColor: const Color(0xFF10B981),
              foregroundColor: Colors.white,
              shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
              padding: const EdgeInsets.symmetric(horizontal: 18, vertical: 12),
            ),
          ),
        ],
      ),
    );
  }
}
