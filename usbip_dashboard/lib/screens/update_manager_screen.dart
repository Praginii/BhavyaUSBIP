import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter/foundation.dart';
import 'package:firebase_core/firebase_core.dart';
import 'package:firebase_auth/firebase_auth.dart';
import 'package:firebase_database/firebase_database.dart';
import 'dart:convert';
// ignore: avoid_web_libraries_in_flutter
import 'dart:js_interop';
import 'package:http/http.dart' as http;

@JS('window.open')
external void _jsWindowOpen(JSString url, JSString target);

/// Professional Real-Time Update Manager Screen for BhavyaUSBIP Admin Panel
class UpdateManagerScreen extends StatefulWidget {
  const UpdateManagerScreen({super.key});

  @override
  State<UpdateManagerScreen> createState() => _UpdateManagerScreenState();
}

class _UpdateManagerScreenState extends State<UpdateManagerScreen>
    with SingleTickerProviderStateMixin {
  // Controllers
  final _versionCtrl = TextEditingController();
  final _urlCtrl     = TextEditingController();
  final _notesCtrl   = TextEditingController();

  // State
  String  _liveVersion   = '';
  String  _liveUrl       = '';
  String  _liveNotes     = '';
  String  _liveUpdatedAt = '';
  bool    _loading       = true;
  bool    _saving        = false;
  String? _saveMsg;
  bool    _saveMsgOk     = true;
  late AnimationController _pulse;

  static const String _versionJsonUrl =
      'https://usbip-c0060.web.app/version.json';

  // Firebase RTDB references
  late final DatabaseReference _latestUpdateRef;
  late final DatabaseReference _releasesRef;

  @override
  void initState() {
    super.initState();
    final db = FirebaseDatabase.instanceFor(
      app: Firebase.app(),
      databaseURL: 'https://usbip-c0060-default-rtdb.firebaseio.com',
    );
    _latestUpdateRef = db.ref('latest_update');
    _releasesRef     = db.ref('update_releases');

    _pulse = AnimationController(
      vsync: this,
      duration: const Duration(seconds: 2),
    )..repeat(reverse: true);

    _listenToLiveVersion();
  }

  @override
  void dispose() {
    _versionCtrl.dispose();
    _urlCtrl.dispose();
    _notesCtrl.dispose();
    _pulse.dispose();
    super.dispose();
  }

  // ── Realtime listener for latest_update with HTTP fallback ──────────────────
  void _listenToLiveVersion() {
    setState(() => _loading = true);

    _latestUpdateRef.onValue.listen((event) async {
      final val = event.snapshot.value;
      if (val is Map) {
        if (mounted) {
          setState(() {
            _liveVersion   = val['version']?.toString() ?? '';
            _liveUrl       = val['download_url']?.toString() ?? '';
            _liveNotes     = val['notes']?.toString() ?? '';
            _liveUpdatedAt = val['updated_at']?.toString() ?? '';
            _loading       = false;

            // Prepopulate form if currently empty
            if (_versionCtrl.text.isEmpty) _versionCtrl.text = _liveVersion;
            if (_urlCtrl.text.isEmpty)     _urlCtrl.text     = _liveUrl;
            if (_notesCtrl.text.isEmpty)   _notesCtrl.text   = _liveNotes;
          });
        }
      } else {
        // Fallback to static hosting version.json if RTDB node is empty
        await _fetchHostingFallback();
      }
    }, onError: (_) async {
      await _fetchHostingFallback();
    });
  }

  Future<void> _fetchHostingFallback() async {
    try {
      final r = await http.get(
        Uri.parse('$_versionJsonUrl?t=${DateTime.now().millisecondsSinceEpoch}'),
      ).timeout(const Duration(seconds: 5));

      if (r.statusCode == 200) {
        final data = json.decode(r.body);
        if (mounted) {
          setState(() {
            _liveVersion = data['version']?.toString() ?? '5.6.0';
            _liveUrl     = data['download_url']?.toString() ?? '';
            _liveNotes   = data['notes']?.toString() ?? '';
            _loading     = false;

            if (_versionCtrl.text.isEmpty) _versionCtrl.text = _liveVersion;
            if (_urlCtrl.text.isEmpty)     _urlCtrl.text     = _liveUrl;
            if (_notesCtrl.text.isEmpty)   _notesCtrl.text   = _liveNotes;
          });
          return;
        }
      }
    } catch (_) {}

    if (mounted) {
      setState(() {
        if (_liveVersion.isEmpty) _liveVersion = '5.3';
        _loading = false;
      });
    }
  }

  // ── Open external URL in browser ───────────────────────────────────────────
  void _openUrl(String url) {
    if (url.isEmpty) return;
    if (kIsWeb) {
      try {
        _jsWindowOpen(url.toJS, '_blank'.toJS);
      } catch (e) {
        _showMsg('Could not open URL: $e', false);
      }
    }
  }

  // ── Convert Google Drive share link to direct download link ────────────────
  void _tryConvertDriveLink() {
    final current = _urlCtrl.text.trim();
    if (current.isEmpty) return;

    final reg1 = RegExp(r'drive\.google\.com\/file\/d\/([a-zA-Z0-9_-]+)');
    final match1 = reg1.firstMatch(current);
    if (match1 != null) {
      final direct = 'https://drive.google.com/uc?export=download&id=${match1.group(1)}';
      _urlCtrl.text = direct;
      _showMsg('✅ Converted Google Drive link to Direct Download URL!', true);
      return;
    }

    final reg2 = RegExp(r'drive\.google\.com\/open\?id=([a-zA-Z0-9_-]+)');
    final match2 = reg2.firstMatch(current);
    if (match2 != null) {
      final direct = 'https://drive.google.com/uc?export=download&id=${match2.group(1)}';
      _urlCtrl.text = direct;
      _showMsg('✅ Converted Google Drive link to Direct Download URL!', true);
      return;
    }

    _showMsg('ℹ️ URL is already a direct link or not a standard Google Drive sharing link.', true);
  }

  // ── Save new version to Firebase RTDB (Live + History log) ────────────────
  Future<void> _publishUpdate() async {
    final newVer   = _versionCtrl.text.trim();
    final newUrl   = _urlCtrl.text.trim();
    final newNotes = _notesCtrl.text.trim();

    if (newVer.isEmpty) {
      _showMsg('Please enter a version number (e.g. 5.3).', false);
      return;
    }

    if (newUrl.isEmpty) {
      _showMsg('Please enter a download URL.', false);
      return;
    }

    setState(() => _saving = true);

    try {
      final currentUserEmail = FirebaseAuth.instance.currentUser?.email ?? 'admin';
      final nowIso = DateTime.now().toIso8601String();

      // 1. Write the "latest_update" node read by Windows Desktop app
      await _latestUpdateRef.set({
        'version':      newVer,
        'download_url': newUrl,
        'notes':        newNotes,
        'updated_at':   nowIso,
        'published_by': currentUserEmail,
      });

      // 2. Write to update_releases history log
      await _releasesRef.push().set({
        'version':      newVer,
        'download_url': newUrl,
        'notes':        newNotes,
        'published_at': nowIso,
        'published_by': currentUserEmail,
      });

      setState(() {
        _liveVersion   = newVer;
        _liveUrl       = newUrl;
        _liveNotes     = newNotes;
        _liveUpdatedAt = nowIso;
      });

      _showMsg(
        '🚀 v$newVer published successfully! Desktop clients will automatically receive the update prompt.',
        true,
      );
    } catch (e) {
      _showMsg('❌ Publish failed: $e', false);
    }

    setState(() => _saving = false);
  }

  void _showMsg(String msg, bool ok) {
    setState(() {
      _saveMsg   = msg;
      _saveMsgOk = ok;
    });
    Future.delayed(const Duration(seconds: 6), () {
      if (mounted) setState(() => _saveMsg = null);
    });
  }

  // ── Copy deploy command ───────────────────────────────────────────────────
  void _copyDeployCmd() {
    Clipboard.setData(const ClipboardData(
      text: 'firebase deploy --only hosting --project usbip-c0060',
    ));
    _showMsg('📋 Command copied to clipboard!', true);
  }

  String _formatDate(String? isoString) {
    if (isoString == null || isoString.isEmpty) return 'Recent';
    try {
      final dt = DateTime.parse(isoString).toLocal();
      final year   = dt.year;
      final month  = dt.month.toString().padLeft(2, '0');
      final day    = dt.day.toString().padLeft(2, '0');
      final hour   = dt.hour.toString().padLeft(2, '0');
      final minute = dt.minute.toString().padLeft(2, '0');
      return '$year-$month-$day $hour:$minute';
    } catch (_) {
      return isoString;
    }
  }

  @override
  Widget build(BuildContext context) {
    return SingleChildScrollView(
      padding: const EdgeInsets.all(24),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          // ── Page Title ────────────────────────────────────────────────────
          Row(
            children: [
              Container(
                padding: const EdgeInsets.all(10),
                decoration: BoxDecoration(
                  color: const Color(0xFF6366F1).withOpacity(0.15),
                  borderRadius: BorderRadius.circular(12),
                  border: Border.all(
                      color: const Color(0xFF6366F1).withOpacity(0.3)),
                ),
                child: const Icon(Icons.rocket_launch_rounded,
                    color: Color(0xFF818CF8), size: 24),
              ),
              const SizedBox(width: 14),
              Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: const [
                  Text('Update Manager',
                      style: TextStyle(
                          color: Colors.white,
                          fontSize: 22,
                          fontWeight: FontWeight.bold)),
                  Text('Instant Realtime App Updates for BhavyaUSBIP Clients',
                      style:
                          TextStyle(color: Colors.white38, fontSize: 13)),
                ],
              ),
              const Spacer(),
              // Quick Refresh button
              IconButton(
                onPressed: () {
                  _latestUpdateRef.get().then((snap) {
                    if (snap.exists && snap.value is Map) {
                      final val = snap.value as Map;
                      setState(() {
                        _liveVersion   = val['version']?.toString() ?? '';
                        _liveUrl       = val['download_url']?.toString() ?? '';
                        _liveNotes     = val['notes']?.toString() ?? '';
                        _liveUpdatedAt = val['updated_at']?.toString() ?? '';
                      });
                      _showMsg('🔄 Refreshed live update state from RTDB', true);
                    }
                  });
                },
                icon: const Icon(Icons.refresh_rounded, color: Colors.white60),
                tooltip: 'Refresh live status from database',
              ),
            ],
          ),

          const SizedBox(height: 24),

          // ── Live Version Card ──────────────────────────────────────────────
          AnimatedBuilder(
            animation: _pulse,
            builder: (context, child) => Container(
              padding: const EdgeInsets.all(22),
              decoration: BoxDecoration(
                gradient: LinearGradient(
                  colors: [
                    Color.lerp(const Color(0xFF6366F1).withOpacity(0.12),
                        const Color(0xFF8B5CF6).withOpacity(0.20),
                        _pulse.value)!,
                    Colors.white.withOpacity(0.02),
                  ],
                  begin: Alignment.topLeft,
                  end: Alignment.bottomRight,
                ),
                borderRadius: BorderRadius.circular(16),
                border: Border.all(
                  color: Color.lerp(
                    const Color(0xFF6366F1).withOpacity(0.3),
                    const Color(0xFF8B5CF6).withOpacity(0.5),
                    _pulse.value,
                  )!,
                ),
              ),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    children: [
                      Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          const Text('LIVE SERVER VERSION',
                              style: TextStyle(
                                  color: Colors.white38,
                                  fontSize: 11,
                                  fontWeight: FontWeight.bold,
                                  letterSpacing: 1.5)),
                          const SizedBox(height: 4),
                          _loading
                              ? const SizedBox(
                                  width: 20,
                                  height: 20,
                                  child: CircularProgressIndicator(
                                      strokeWidth: 2,
                                      color: Color(0xFF818CF8)),
                                )
                              : Text(
                                  'v${_liveVersion.isEmpty ? "—" : _liveVersion}',
                                  style: const TextStyle(
                                      color: Colors.white,
                                      fontSize: 32,
                                      fontWeight: FontWeight.bold),
                                ),
                        ],
                      ),
                      const SizedBox(width: 24),
                      Container(width: 1, height: 50, color: Colors.white12),
                      const SizedBox(width: 24),
                      Expanded(
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            const Text('Current Release Notes',
                                style: TextStyle(
                                    color: Colors.white38, fontSize: 11)),
                            const SizedBox(height: 4),
                            Text(
                              _liveNotes.isEmpty
                                  ? 'No notes published yet.'
                                  : _liveNotes,
                              style: const TextStyle(
                                  color: Colors.white70, fontSize: 13),
                              maxLines: 2,
                              overflow: TextOverflow.ellipsis,
                            ),
                            if (_liveUpdatedAt.isNotEmpty) ...[
                              const SizedBox(height: 4),
                              Text(
                                'Published: ${_formatDate(_liveUpdatedAt)}',
                                style: const TextStyle(color: Colors.white38, fontSize: 10),
                              ),
                            ],
                          ],
                        ),
                      ),
                      const SizedBox(width: 16),
                      // Live Pulse indicator
                      Container(
                        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 5),
                        decoration: BoxDecoration(
                          color: const Color(0xFF10B981).withOpacity(0.12),
                          borderRadius: BorderRadius.circular(20),
                          border: Border.all(
                            color: const Color(0xFF10B981).withOpacity(0.3),
                          ),
                        ),
                        child: Row(
                          mainAxisSize: MainAxisSize.min,
                          children: [
                            Container(
                              width: 8,
                              height: 8,
                              decoration: BoxDecoration(
                                shape: BoxShape.circle,
                                color: Color.lerp(const Color(0xFF10B981),
                                    const Color(0xFF34D399), _pulse.value),
                                boxShadow: [
                                  BoxShadow(
                                    color: const Color(0xFF10B981)
                                        .withOpacity(0.4 + _pulse.value * 0.3),
                                    blurRadius: 6,
                                    spreadRadius: 1,
                                  ),
                                ],
                              ),
                            ),
                            const SizedBox(width: 6),
                            const Text('RTDB Live',
                                style: TextStyle(
                                    color: Color(0xFF10B981),
                                    fontSize: 11,
                                    fontWeight: FontWeight.bold)),
                          ],
                        ),
                      ),
                    ],
                  ),
                  if (_liveUrl.isNotEmpty) ...[
                    const SizedBox(height: 14),
                    const Divider(color: Colors.white10),
                    const SizedBox(height: 8),
                    Row(
                      children: [
                        const Icon(Icons.link_rounded, color: Color(0xFF818CF8), size: 16),
                        const SizedBox(width: 8),
                        Expanded(
                          child: SelectableText(
                            _liveUrl,
                            style: const TextStyle(color: Colors.white60, fontSize: 12),
                          ),
                        ),
                        const SizedBox(width: 10),
                        // Copy URL Button
                        IconButton(
                          icon: const Icon(Icons.copy_rounded, color: Colors.white54, size: 16),
                          tooltip: 'Copy Live Download Link',
                          onPressed: () {
                            Clipboard.setData(ClipboardData(text: _liveUrl));
                            _showMsg('📋 Download URL copied to clipboard!', true);
                          },
                        ),
                        // Test URL Button
                        TextButton.icon(
                          onPressed: () => _openUrl(_liveUrl),
                          icon: const Icon(Icons.open_in_new_rounded, size: 14),
                          label: const Text('Test Link', style: TextStyle(fontSize: 12)),
                          style: TextButton.styleFrom(
                            foregroundColor: const Color(0xFF818CF8),
                            padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
                          ),
                        ),
                      ],
                    ),
                  ],
                ],
              ),
            ),
          ),

          const SizedBox(height: 24),

          // ── Publish New Update Form ────────────────────────────────────────
          Container(
            padding: const EdgeInsets.all(24),
            decoration: BoxDecoration(
              color: Colors.white.withOpacity(0.03),
              borderRadius: BorderRadius.circular(16),
              border: Border.all(color: Colors.white.withOpacity(0.08)),
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(
                  mainAxisAlignment: MainAxisAlignment.spaceBetween,
                  children: [
                    Row(
                      children: const [
                        Icon(Icons.upload_rounded,
                            color: Color(0xFF818CF8), size: 20),
                        SizedBox(width: 10),
                        Text('Publish New Release',
                            style: TextStyle(
                                color: Colors.white,
                                fontSize: 16,
                                fontWeight: FontWeight.bold)),
                      ],
                    ),
                    // Quick presets
                    Row(
                      children: [
                        ActionChip(
                          avatar: const Icon(Icons.auto_fix_high, size: 14, color: Color(0xFF818CF8)),
                          label: const Text('Fill v5.3 Defaults', style: TextStyle(fontSize: 12, color: Colors.white70)),
                          backgroundColor: Colors.white.withOpacity(0.05),
                          side: BorderSide(color: Colors.white.withOpacity(0.1)),
                          onPressed: () {
                            setState(() {
                              _versionCtrl.text = '5.3';
                              if (_urlCtrl.text.isEmpty) {
                                _urlCtrl.text = 'https://drive.google.com/uc?export=download&id=YOUR_FILE_ID';
                              }
                              _notesCtrl.text = 'v5.3: Professional real-time auto-update system, enhanced stability, and instant synchronization.';
                            });
                          },
                        ),
                      ],
                    ),
                  ],
                ),

                const SizedBox(height: 20),

                // Version + URL row
                Row(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Flexible(
                      flex: 1,
                      child: _buildField(
                        controller: _versionCtrl,
                        label: 'Version Number',
                        hint: 'e.g. 5.3',
                        icon: Icons.tag_rounded,
                      ),
                    ),
                    const SizedBox(width: 16),
                    Flexible(
                      flex: 3,
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          _buildField(
                            controller: _urlCtrl,
                            label: 'Download Link (Google Drive / Direct URL)',
                            hint: 'https://drive.google.com/uc?export=download&id=... or direct URL',
                            icon: Icons.link_rounded,
                          ),
                          const SizedBox(height: 6),
                          Row(
                            children: [
                              TextButton.icon(
                                onPressed: _tryConvertDriveLink,
                                icon: const Icon(Icons.transform_rounded, size: 14),
                                label: const Text('Convert Google Drive Share Link to Direct Link', style: TextStyle(fontSize: 11)),
                                style: TextButton.styleFrom(
                                  foregroundColor: const Color(0xFF818CF8),
                                  padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 2),
                                ),
                              ),
                              const Spacer(),
                              if (_urlCtrl.text.isNotEmpty)
                                TextButton.icon(
                                  onPressed: () => _openUrl(_urlCtrl.text.trim()),
                                  icon: const Icon(Icons.open_in_new_rounded, size: 14),
                                  label: const Text('Test Entered URL', style: TextStyle(fontSize: 11)),
                                  style: TextButton.styleFrom(
                                    foregroundColor: const Color(0xFF10B981),
                                    padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 2),
                                  ),
                                ),
                            ],
                          ),
                        ],
                      ),
                    ),
                  ],
                ),

                const SizedBox(height: 12),

                // Release Notes
                _buildField(
                  controller: _notesCtrl,
                  label: 'Release Notes / What\'s New',
                  hint: 'Describe the key improvements in this version...',
                  icon: Icons.notes_rounded,
                  maxLines: 3,
                ),

                const SizedBox(height: 20),

                // Action buttons
                Row(
                  children: [
                    // Publish button
                    SizedBox(
                      height: 48,
                      child: ElevatedButton.icon(
                        onPressed: _saving ? null : _publishUpdate,
                        style: ElevatedButton.styleFrom(
                          backgroundColor: const Color(0xFF6366F1),
                          foregroundColor: Colors.white,
                          disabledBackgroundColor:
                              const Color(0xFF6366F1).withOpacity(0.4),
                          shape: RoundedRectangleBorder(
                              borderRadius: BorderRadius.circular(12)),
                          padding: const EdgeInsets.symmetric(
                              horizontal: 24, vertical: 12),
                          elevation: 2,
                        ),
                        icon: _saving
                            ? const SizedBox(
                                width: 16,
                                height: 16,
                                child: CircularProgressIndicator(
                                    strokeWidth: 2, color: Colors.white),
                              )
                            : const Icon(Icons.rocket_launch_rounded,
                                size: 18),
                        label: Text(_saving
                            ? 'Publishing to RTDB…'
                            : '🚀  Publish Update to All Clients'),
                      ),
                    ),

                    const SizedBox(width: 12),

                    // Copy deploy command
                    SizedBox(
                      height: 48,
                      child: OutlinedButton.icon(
                        onPressed: _copyDeployCmd,
                        style: OutlinedButton.styleFrom(
                          foregroundColor: const Color(0xFF818CF8),
                          side: const BorderSide(
                              color: Color(0xFF6366F1), width: 1),
                          shape: RoundedRectangleBorder(
                              borderRadius: BorderRadius.circular(12)),
                          padding: const EdgeInsets.symmetric(
                              horizontal: 20, vertical: 12),
                        ),
                        icon: const Icon(Icons.copy_rounded, size: 16),
                        label: const Text('Copy Web Deploy Cmd'),
                      ),
                    ),
                  ],
                ),

                // Status message
                if (_saveMsg != null) ...[
                  const SizedBox(height: 16),
                  AnimatedContainer(
                    duration: const Duration(milliseconds: 300),
                    padding: const EdgeInsets.symmetric(
                        horizontal: 16, vertical: 10),
                    decoration: BoxDecoration(
                      color: (_saveMsgOk
                              ? const Color(0xFF10B981)
                              : const Color(0xFFEF4444))
                          .withOpacity(0.1),
                      borderRadius: BorderRadius.circular(10),
                      border: Border.all(
                        color: (_saveMsgOk
                                ? const Color(0xFF10B981)
                                : const Color(0xFFEF4444))
                            .withOpacity(0.3),
                      ),
                    ),
                    child: Text(
                      _saveMsg!,
                      style: TextStyle(
                        color: _saveMsgOk
                            ? const Color(0xFF10B981)
                            : const Color(0xFFEF4444),
                        fontSize: 13,
                        fontWeight: FontWeight.w500,
                      ),
                    ),
                  ),
                ],
              ],
            ),
          ),

          const SizedBox(height: 24),

          // ── Deploy Guide / Workflow ───────────────────────────────────────
          Container(
            padding: const EdgeInsets.all(20),
            decoration: BoxDecoration(
              color: const Color(0xFF1E293B).withOpacity(0.6),
              borderRadius: BorderRadius.circular(16),
              border: Border.all(color: Colors.white.withOpacity(0.06)),
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(children: const [
                  Icon(Icons.auto_awesome,
                      color: Color(0xFF10B981), size: 18),
                  SizedBox(width: 8),
                  Text('Professional Update Workflow',
                      style: TextStyle(
                          color: Colors.white,
                          fontWeight: FontWeight.bold,
                          fontSize: 14)),
                ]),
                const SizedBox(height: 14),
                ..._steps.map((s) => Padding(
                  padding: const EdgeInsets.only(bottom: 10),
                  child: Row(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Container(
                        width: 24,
                        height: 24,
                        decoration: BoxDecoration(
                          shape: BoxShape.circle,
                          color: const Color(0xFF6366F1).withOpacity(0.2),
                          border: Border.all(
                              color: const Color(0xFF6366F1).withOpacity(0.4)),
                        ),
                        child: Center(
                          child: Text(
                            '${_steps.indexOf(s) + 1}',
                            style: const TextStyle(
                                color: Color(0xFF818CF8),
                                fontSize: 11,
                                fontWeight: FontWeight.bold),
                          ),
                        ),
                      ),
                      const SizedBox(width: 10),
                      Expanded(
                        child: Text(s,
                            style: const TextStyle(
                                color: Colors.white70, fontSize: 13)),
                      ),
                    ],
                  ),
                )),
                const SizedBox(height: 8),
                Container(
                  padding: const EdgeInsets.all(12),
                  decoration: BoxDecoration(
                    color: const Color(0xFF0F172A),
                    borderRadius: BorderRadius.circular(10),
                    border: Border.all(color: const Color(0xFF6366F1).withOpacity(0.3)),
                  ),
                  child: Row(
                    children: [
                      const Icon(Icons.info_outline, color: Color(0xFF818CF8), size: 16),
                      const SizedBox(width: 10),
                      const Expanded(
                        child: Text(
                          'Zero CLI Redeploy: Publishing here instantly updates all BhavyaUSBIP desktop apps via Firebase Realtime Database without needing firebase deploy.',
                          style: TextStyle(color: Colors.white60, fontSize: 12),
                        ),
                      ),
                    ],
                  ),
                ),
              ],
            ),
          ),

          const SizedBox(height: 24),

          // ── Release History ───────────────────────────────────────────────
          Container(
            padding: const EdgeInsets.all(20),
            decoration: BoxDecoration(
              color: Colors.white.withOpacity(0.02),
              borderRadius: BorderRadius.circular(16),
              border: Border.all(color: Colors.white.withOpacity(0.06)),
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(children: const [
                  Icon(Icons.history_rounded,
                      color: Color(0xFF818CF8), size: 18),
                  SizedBox(width: 8),
                  Text('Release History Log',
                      style: TextStyle(
                          color: Colors.white,
                          fontWeight: FontWeight.bold,
                          fontSize: 14)),
                ]),
                const SizedBox(height: 16),
                _buildReleaseHistory(),
              ],
            ),
          ),
        ],
      ),
    );
  }

  // ── Helper: Text field ────────────────────────────────────────────────────
  Widget _buildField({
    required TextEditingController controller,
    required String label,
    required String hint,
    required IconData icon,
    int maxLines = 1,
  }) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(label,
            style: const TextStyle(
                color: Colors.white60, fontSize: 12, fontWeight: FontWeight.w500)),
        const SizedBox(height: 6),
        TextFormField(
          controller: controller,
          maxLines: maxLines,
          style: const TextStyle(color: Colors.white, fontSize: 14),
          decoration: InputDecoration(
            hintText: hint,
            hintStyle: const TextStyle(color: Colors.white24, fontSize: 13),
            prefixIcon: Icon(icon, color: const Color(0xFF818CF8), size: 18),
            filled: true,
            fillColor: Colors.white.withOpacity(0.05),
            border: OutlineInputBorder(
              borderRadius: BorderRadius.circular(12),
              borderSide: BorderSide(color: Colors.white.withOpacity(0.1)),
            ),
            enabledBorder: OutlineInputBorder(
              borderRadius: BorderRadius.circular(12),
              borderSide: BorderSide(color: Colors.white.withOpacity(0.1)),
            ),
            focusedBorder: OutlineInputBorder(
              borderRadius: BorderRadius.circular(12),
              borderSide: const BorderSide(color: Color(0xFF6366F1), width: 1.5),
            ),
            contentPadding: const EdgeInsets.symmetric(
                horizontal: 14, vertical: 14),
          ),
        ),
      ],
    );
  }

  static const List<String> _steps = [
    'Build BhavyaUSBIP_Setup.exe with Inno Setup (Version 5.3).',
    'Upload the .exe file to your Google Drive / Cloud and copy its shareable link.',
    'Enter the version number, paste download link, and add release notes.',
    'Click "🚀 Publish Update to All Clients" — this updates Firebase RTDB immediately.',
    'All running or newly launched Windows apps check RTDB and prompt users with a 1-click update!',
  ];

  Widget _buildReleaseHistory() {
    return StreamBuilder(
      stream: _releasesRef.orderByChild('published_at').onValue,
      builder: (context, snapshot) {
        if (!snapshot.hasData || snapshot.data!.snapshot.value == null) {
          return const Padding(
            padding: EdgeInsets.symmetric(vertical: 12.0),
            child: Text('No previous releases found in history log.',
                style: TextStyle(color: Colors.white54, fontSize: 13)),
          );
        }

        final raw = snapshot.data!.snapshot.value;
        if (raw is! Map) {
          return const SizedBox.shrink();
        }

        final releases = <Map<String, dynamic>>[];
        raw.forEach((key, value) {
          if (value is Map) {
            final map = Map<String, dynamic>.from(value);
            map['_key'] = key.toString();
            releases.add(map);
          }
        });

        // Sort descending by published_at
        releases.sort((a, b) =>
            (b['published_at']?.toString() ?? '').compareTo(a['published_at']?.toString() ?? ''));

        return ListView.separated(
          shrinkWrap: true,
          physics: const NeverScrollableScrollPhysics(),
          itemCount: releases.length,
          separatorBuilder: (context, index) => const Divider(color: Colors.white10),
          itemBuilder: (ctx, i) {
            final rel = releases[i];
            final ver = rel['version']?.toString() ?? '';
            final notes = rel['notes']?.toString() ?? '';
            final url = rel['download_url']?.toString() ?? '';
            final date = _formatDate(rel['published_at']?.toString());
            final isCurrentLive = ver == _liveVersion;

            return Padding(
              padding: const EdgeInsets.symmetric(vertical: 8),
              child: Row(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  // Version badge
                  Container(
                    padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 6),
                    decoration: BoxDecoration(
                      color: isCurrentLive
                          ? const Color(0xFF10B981).withOpacity(0.15)
                          : const Color(0xFF6366F1).withOpacity(0.12),
                      borderRadius: BorderRadius.circular(10),
                      border: Border.all(
                        color: isCurrentLive
                            ? const Color(0xFF10B981).withOpacity(0.3)
                            : const Color(0xFF6366F1).withOpacity(0.2),
                      ),
                    ),
                    child: Text(
                      'v$ver',
                      style: TextStyle(
                        color: isCurrentLive ? const Color(0xFF10B981) : const Color(0xFF818CF8),
                        fontWeight: FontWeight.bold,
                        fontSize: 13,
                      ),
                    ),
                  ),
                  const SizedBox(width: 14),
                  // Details
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Row(
                          children: [
                            Text(
                              date,
                              style: const TextStyle(color: Colors.white38, fontSize: 12),
                            ),
                            if (isCurrentLive) ...[
                              const SizedBox(width: 8),
                              Container(
                                padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
                                decoration: BoxDecoration(
                                  color: const Color(0xFF10B981).withOpacity(0.1),
                                  borderRadius: BorderRadius.circular(6),
                                ),
                                child: const Text(
                                  'ACTIVE LIVE',
                                  style: TextStyle(
                                    color: Color(0xFF10B981),
                                    fontSize: 9,
                                    fontWeight: FontWeight.bold,
                                  ),
                                ),
                              ),
                            ],
                          ],
                        ),
                        if (notes.isNotEmpty) ...[
                          const SizedBox(height: 4),
                          Text(
                            notes,
                            style: const TextStyle(color: Colors.white70, fontSize: 13),
                          ),
                        ],
                        if (url.isNotEmpty) ...[
                          const SizedBox(height: 4),
                          SelectableText(
                            url,
                            style: TextStyle(
                              color: Colors.white.withOpacity(0.35),
                              fontSize: 11,
                              fontFamily: 'monospace',
                            ),
                          ),
                        ],
                      ],
                    ),
                  ),
                  const SizedBox(width: 10),
                  // Actions: Copy & Test
                  if (url.isNotEmpty) ...[
                    IconButton(
                      icon: const Icon(Icons.copy_rounded, color: Colors.white38, size: 16),
                      tooltip: 'Copy URL',
                      onPressed: () {
                        Clipboard.setData(ClipboardData(text: url));
                        _showMsg('📋 Download URL copied to clipboard!', true);
                      },
                    ),
                    IconButton(
                      icon: const Icon(Icons.open_in_new_rounded, color: Color(0xFF818CF8), size: 16),
                      tooltip: 'Test URL in browser',
                      onPressed: () => _openUrl(url),
                    ),
                  ],
                  // Delete history item
                  IconButton(
                    icon: const Icon(Icons.delete_outline, color: Colors.white24, size: 16),
                    tooltip: 'Remove from history log',
                    onPressed: () async {
                      final key = rel['_key'];
                      if (key != null) {
                        await _releasesRef.child(key.toString()).remove();
                        _showMsg('🗑️ Release removed from history.', true);
                      }
                    },
                  ),
                ],
              ),
            );
          },
        );
      },
    );
  }
}
