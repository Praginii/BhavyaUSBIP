import 'package:flutter/material.dart';
import 'package:firebase_core/firebase_core.dart';
import 'package:firebase_auth/firebase_auth.dart';
import 'package:firebase_database/firebase_database.dart';
import '../models/models.dart';
import 'update_manager_screen.dart';
import '../web_utils.dart';
import 'dart:ui';
import 'dart:async';

class DashboardScreen extends StatefulWidget {
  const DashboardScreen({super.key});

  @override
  State<DashboardScreen> createState() => _DashboardScreenState();
}

class _DashboardScreenState extends State<DashboardScreen> {
  String? _selectedComputerId;
  final FirebaseAuth _auth = FirebaseAuth.instance;
  late final DatabaseReference _computersRef;
  late final Stream<DatabaseEvent> _computersStream;
  
  // Cache maps for Admin mode
  final Map<String, String> _computerUserIds = {}; // compId -> ownerUid
  final Map<String, String> _userEmails = {};      // ownerUid -> email

  // Timer to force periodic redraws of online/offline status based on last_seen heartbeat
  Timer? _heartbeatTimer;

  bool _isManagingUsers  = false;
  bool _isManagingUpdate = false;
  String _userSearchQuery = '';

  @override
  void initState() {
    super.initState();
    final uid = _auth.currentUser?.uid ?? '';
    final isAdmin = _auth.currentUser?.email == 'pravin.verma4@gmail.com';
    
    // Admin listens to the root users node, regular user listens to their computers
    _computersRef = FirebaseDatabase.instanceFor(
      app: Firebase.app(),
      databaseURL: Firebase.app().options.databaseURL,
    ).ref(isAdmin ? 'users' : 'users/$uid/computers');
    _computersStream = _computersRef.onValue;
    
    // Refresh UI every 10 seconds to update online status elapsed time
    _heartbeatTimer = Timer.periodic(const Duration(seconds: 10), (timer) {
      if (mounted) setState(() {});
    });
  }

  @override
  void dispose() {
    _heartbeatTimer?.cancel();
    super.dispose();
  }

  Future<void> _logout() async {
    await _auth.signOut();
  }

  Future<void> _sendDeviceCommand(String compId, UsbDevice dev, String command) async {
    try {
      final uid = _auth.currentUser?.uid ?? '';
      final isAdmin = _auth.currentUser?.email == 'pravin.verma4@gmail.com';
      final targetUid = isAdmin ? (_computerUserIds[compId] ?? '') : uid;
      if (targetUid.isEmpty) return;

      final db = FirebaseDatabase.instanceFor(
        app: Firebase.app(),
        databaseURL: Firebase.app().options.databaseURL,
      );
      final owner = db.ref('users/$targetUid');
      final server = compId.split('/').last;
      final devRef = owner.child('computers/$server/usb_devices/${dev.id}');
      String? target;
      if (command == 'connect' || command == 'disconnect') {
        if (dev.allowedClientId.isNotEmpty) {
          target = dev.allowedClientId;
        } else if (command == 'disconnect') {
          final current = await devRef.get();
          final holder = current.child('attached_client_id').value?.toString() ?? '';
          target = holder.isNotEmpty ? holder : current.child('target_client_id').value?.toString();
        } else {
          final clients = await owner.child('clients').get();
          final offset = await db.ref('.info/serverTimeOffset').onValue
              .map<Object?>((event) => event.snapshot.value)
              .timeout(const Duration(seconds: 2), onTimeout: (sink) => sink.add(0))
              .first;
          final now = DateTime.now().millisecondsSinceEpoch + (offset is num ? offset.toInt() : 0);
          final choices = <String, String>{};
          for (final client in clients.children) {
            final id = client.key;
            final seen = client.child('last_seen_ms').value;
            if (id == null || id == server || client.child('online').value != true ||
                seen is! num || (now - seen).abs() > 90000) continue;
            choices[id] = client.child('name').value?.toString() ?? id;
          }
          if (choices.isEmpty) throw StateError('No other Windows PC is online');
          if (!mounted) return;
          target = await showDialog<String>(
            context: context,
            builder: (ctx) => SimpleDialog(
              title: const Text('Choose Windows PC'),
              children: [
                for (final pc in choices.entries)
                  SimpleDialogOption(
                    onPressed: () => Navigator.pop(ctx, pc.key),
                    child: Text('${pc.value} (${pc.key})'),
                  ),
              ],
            ),
          );
          if (target == null || !mounted) return;
        }
      }
      
      await devRef.update({
        if (command == 'connect' || command == 'disconnect') ...{
          'target_client_id': target ?? '',
          'command_issued_at_ms': ServerValue.timestamp,
          if (command == 'connect') 'attached_client_id': '',
        },
        'command': command,
        'command_status': 'pending',
      });
    } catch (e) {
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(content: Text('Failed to send command: $e')),
      );
    }
  }

  Future<void> _deleteComputer(String compId, String compName) async {
    final uid = _auth.currentUser?.uid ?? '';
    final isAdmin = _auth.currentUser?.email == 'pravin.verma4@gmail.com';
    final targetUid = isAdmin ? (_computerUserIds[compId] ?? '') : uid;
    if (targetUid.isEmpty) return;

    final confirm = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        backgroundColor: const Color(0xFF1E293B),
        title: const Text('Delete Server', style: TextStyle(color: Colors.white, fontWeight: FontWeight.bold)),
        content: Text('Are you sure you want to delete server "$compName" from the database?\nThis action cannot be undone.', style: const TextStyle(color: Colors.white70)),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(context, false),
            child: const Text('Cancel', style: TextStyle(color: Colors.white54)),
          ),
          TextButton(
            onPressed: () => Navigator.pop(context, true),
            style: TextButton.styleFrom(foregroundColor: Colors.redAccent),
            child: const Text('Delete'),
          ),
        ],
      ),
    );

    if (confirm == true) {
      try {
        await FirebaseDatabase.instanceFor(
          app: Firebase.app(),
          databaseURL: Firebase.app().options.databaseURL,
        ).ref('users/$targetUid/computers/${compId.split("/").last}').remove();

        if (!mounted) return;
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('Server "$compName" has been deleted.')),
        );
        
        setState(() {
          if (_selectedComputerId == compId) {
            _selectedComputerId = null;
          }
        });
      } catch (e) {
        if (!mounted) return;
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('Failed to delete server: $e')),
        );
      }
    }
  }

  bool _isComputerOnline(ServerComputer computer) {
    if (!computer.online) return false;
    if (computer.lastSeen == 0) return true;
    final nowSeconds = DateTime.now().millisecondsSinceEpoch ~/ 1000;
    // Allow 90s window with .abs() to prevent false offline status due to clock skew
    return (nowSeconds - computer.lastSeen).abs() <= 90;
  }

  String _getComputerOwner(String compId) {
    final ownerUid = _computerUserIds[compId];
    if (ownerUid == null) return 'Unknown Owner';
    final email = _userEmails[ownerUid];
    return (email != null && email.isNotEmpty) ? email : ownerUid;
  }

  @override
  Widget build(BuildContext context) {
    final size = MediaQuery.of(context).size;
    final isDesktop = size.width > 900;
    final email = _auth.currentUser?.email ?? 'User';
    final isAdmin = email == 'pravin.verma4@gmail.com';

    return Scaffold(
      body: Stack(
        children: [
          // Background Gradient matching login page
          Container(
            decoration: const BoxDecoration(
              gradient: LinearGradient(
                begin: Alignment.topLeft,
                end: Alignment.bottomRight,
                colors: [
                  Color(0xFF0F172A), // Slate 900
                  Color(0xFF1E1B4B), // Indigo 950
                  Color(0xFF311042), // Deep Purple 950
                ],
              ),
            ),
          ),
          
          // Glow decorations
          Positioned(
            top: -150,
            right: -100,
            child: Container(
              width: 500,
              height: 500,
              decoration: BoxDecoration(
                shape: BoxShape.circle,
                boxShadow: [
                  BoxShadow(
                    color: const Color(0xFF6366F1).withOpacity(0.12),
                    blurRadius: 150,
                    spreadRadius: 50,
                  ),
                ],
              ),
            ),
          ),
          Positioned(
            bottom: -150,
            left: -100,
            child: Container(
              width: 500,
              height: 500,
              decoration: BoxDecoration(
                shape: BoxShape.circle,
                boxShadow: [
                  BoxShadow(
                    color: const Color(0xFFD946EF).withOpacity(0.08),
                    blurRadius: 150,
                    spreadRadius: 50,
                  ),
                ],
              ),
            ),
          ),

          // Main Layout
          SafeArea(
            child: Column(
              children: [
                // Real-time Header bar
                _buildHeader(email, isAdmin),

                // Main Workspace
                Expanded(
                  child: StreamBuilder<DatabaseEvent>(
                    stream: _computersStream,
                    builder: (context, snapshot) {
                      if (snapshot.connectionState == ConnectionState.waiting) {
                        return const Center(
                          child: CircularProgressIndicator(
                            valueColor: AlwaysStoppedAnimation<Color>(Color(0xFF818CF8)),
                          ),
                        );
                      }

                      if (snapshot.hasError) {
                        return Center(
                          child: Text(
                            'Error: ${snapshot.error}',
                            style: const TextStyle(color: Colors.redAccent),
                          ),
                        );
                      }

                      // Parse Computers and devices
                      final computers = <ServerComputer>[];
                      final devicesMap = <String, List<UsbDevice>>{};
                      final usersList = <UserAccount>[];

                      // Clear caches to repopulate on change
                      _computerUserIds.clear();
                      _userEmails.clear();

                      if (snapshot.hasData && snapshot.data!.snapshot.value != null) {
                        final rawData = snapshot.data!.snapshot.value;
                        if (isAdmin) {
                          // Admin parses multiple user directories
                          if (rawData is Map) {
                            rawData.forEach((uid, userVal) {
                              if (userVal is Map) {
                                // Extract email
                                final uEmail = userVal['email']?.toString() ?? '';
                                _userEmails[uid.toString()] = uEmail;

                                final uDisabled = userVal['disabled'] == true;

                                final rawComputers = userVal['computers'];
                                int compCount = 0;
                                if (rawComputers is Map) {
                                  compCount = rawComputers.length;
                                  rawComputers.forEach((compId, compVal) {
                                    if (compVal is Map) {
                                      final computer = ServerComputer.fromMap('$uid/$compId', compVal);
                                      computers.add(computer);
                                      _computerUserIds[computer.id] = uid.toString();

                                      // Parse devices
                                      final rawDevices = compVal['usb_devices'];
                                      final devList = <UsbDevice>[];
                                      if (rawDevices is Map) {
                                        rawDevices.forEach((devId, devVal) {
                                          if (devVal is Map) {
                                            devList.add(UsbDevice.fromMap(devId.toString(), devVal));
                                          }
                                        });
                                      }
                                      devicesMap[computer.id] = devList;
                                    }
                                  });
                                }
                                usersList.add(UserAccount(
                                  uid: uid.toString(),
                                  email: uEmail.isNotEmpty ? uEmail : 'No email',
                                  disabled: uDisabled,
                                  serversCount: compCount,
                                ));
                              }
                            });
                          }
                        } else {
                          // Regular user only parses their own computers
                          if (rawData is Map) {
                            rawData.forEach((compId, compVal) {
                              if (compVal is Map) {
                                final computer = ServerComputer.fromMap(compId.toString(), compVal);
                                computers.add(computer);

                                // Parse nested usb_devices
                                final rawDevices = compVal['usb_devices'];
                                final devList = <UsbDevice>[];
                                if (rawDevices is Map) {
                                  rawDevices.forEach((devId, devVal) {
                                    if (devVal is Map) {
                                      devList.add(UsbDevice.fromMap(devId.toString(), devVal));
                                    }
                                  });
                                }
                                devicesMap[computer.id] = devList;
                              }
                            });
                          }
                        }
                      }

                      // Sort computers: Online first, then by name
                      computers.sort((a, b) {
                        final aOnline = _isComputerOnline(a);
                        final bOnline = _isComputerOnline(b);
                        if (aOnline != bOnline) {
                          return aOnline ? -1 : 1;
                        }
                        return a.name.toLowerCase().compareTo(b.name.toLowerCase());
                      });

                      // Select first computer if none selected
                      if (_selectedComputerId == null && computers.isNotEmpty) {
                        _selectedComputerId = computers.first.id;
                      }

                      if (_isManagingUsers && isAdmin) {
                        return _buildUserManagementView(usersList);
                      }

                      if (_isManagingUpdate && isAdmin) {
                        return const UpdateManagerScreen();
                      }

                      final activeComputer = computers.isNotEmpty
                          ? computers.firstWhere((c) => c.id == _selectedComputerId,
                              orElse: () => computers.first)
                          : null;
                      final activeDevices = activeComputer != null
                          ? (devicesMap[activeComputer.id] ?? [])
                          : <UsbDevice>[];

                      if (computers.isEmpty) {
                        return _buildEmptyState();
                      }

                      return isDesktop
                          ? Row(
                              children: [
                                // Sidebar for Servers List
                                SizedBox(
                                  width: 340,
                                  child: _buildSidebar(computers, activeComputer, isAdmin),
                                ),
                                // Main Panel for USB Devices Grid
                                Expanded(
                                  child: _buildMainPanel(activeComputer!, activeDevices, isAdmin),
                                ),
                              ],
                            )
                          : Column(
                              children: [
                                // Horizontal/Compact servers selector on mobile
                                Container(
                                  height: 110,
                                  padding: const EdgeInsets.symmetric(vertical: 8),
                                  child: ListView.builder(
                                    scrollDirection: Axis.horizontal,
                                    itemCount: computers.length,
                                    padding: const EdgeInsets.symmetric(horizontal: 16),
                                    itemBuilder: (context, index) {
                                      final comp = computers[index];
                                      final isSelected = comp.id == _selectedComputerId;
                                      final online = _isComputerOnline(comp);
                                      return Padding(
                                        padding: const EdgeInsets.only(right: 12),
                                        child: InkWell(
                                          onTap: () {
                                            setState(() {
                                              _selectedComputerId = comp.id;
                                            });
                                          },
                                          borderRadius: BorderRadius.circular(16),
                                          child: AnimatedContainer(
                                            duration: const Duration(milliseconds: 200),
                                            width: 170,
                                            padding: const EdgeInsets.all(12),
                                            decoration: BoxDecoration(
                                              color: isSelected
                                                  ? Colors.white.withOpacity(0.08)
                                                  : Colors.white.withOpacity(0.02),
                                              borderRadius: BorderRadius.circular(16),
                                              border: Border.all(
                                                color: isSelected
                                                    ? const Color(0xFF6366F1).withOpacity(0.4)
                                                    : Colors.white.withOpacity(0.05),
                                                width: 1.5,
                                              ),
                                            ),
                                            child: Column(
                                              crossAxisAlignment: CrossAxisAlignment.start,
                                              mainAxisAlignment: MainAxisAlignment.center,
                                              children: [
                                                Row(
                                                  children: [
                                                    Container(
                                                      width: 8,
                                                      height: 8,
                                                      decoration: BoxDecoration(
                                                        shape: BoxShape.circle,
                                                        color: online ? const Color(0xFF10B981) : Colors.grey,
                                                      ),
                                                    ),
                                                    const SizedBox(width: 8),
                                                    Expanded(
                                                      child: Text(
                                                        comp.name,
                                                        maxLines: 1,
                                                        overflow: TextOverflow.ellipsis,
                                                        style: const TextStyle(
                                                          color: Colors.white,
                                                          fontWeight: FontWeight.bold,
                                                          fontSize: 14,
                                                        ),
                                                      ),
                                                    ),
                                                  ],
                                                ),
                                                const SizedBox(height: 4),
                                                Text(
                                                  comp.hostname,
                                                  maxLines: 1,
                                                  overflow: TextOverflow.ellipsis,
                                                  style: TextStyle(
                                                    color: Colors.white.withOpacity(0.5),
                                                    fontSize: 11,
                                                  ),
                                                ),
                                                if (isAdmin) ...[
                                                  const SizedBox(height: 4),
                                                  Text(
                                                    _getComputerOwner(comp.id),
                                                    maxLines: 1,
                                                    overflow: TextOverflow.ellipsis,
                                                    style: const TextStyle(
                                                      color: Color(0xFF818CF8),
                                                      fontSize: 9,
                                                      fontWeight: FontWeight.bold,
                                                    ),
                                                  ),
                                                ],
                                              ],
                                            ),
                                          ),
                                        ),
                                      );
                                    },
                                  ),
                                ),
                                // Mobile view for Devices
                                Expanded(
                                  child: _buildMainPanel(activeComputer!, activeDevices, isAdmin),
                                ),
                              ],
                            );
                    },
                  ),
                ),
              ],
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildHeader(String email, bool isAdmin) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 24, vertical: 16),
      decoration: BoxDecoration(
        color: Colors.black.withOpacity(0.2),
        border: Border(
          bottom: BorderSide(
            color: Colors.white.withOpacity(0.05),
            width: 1,
          ),
        ),
      ),
      child: Row(
        mainAxisAlignment: MainAxisAlignment.spaceBetween,
        children: [
          Row(
            children: [
              Container(
                padding: const EdgeInsets.all(8),
                decoration: BoxDecoration(
                  color: const Color(0xFF6366F1).withOpacity(0.1),
                  borderRadius: BorderRadius.circular(10),
                  border: Border.all(
                    color: const Color(0xFF6366F1).withOpacity(0.3),
                    width: 1,
                  ),
                ),
                child: const Icon(
                  Icons.settings_input_hdmi,
                  color: Color(0xFF818CF8),
                  size: 20,
                ),
              ),
              const SizedBox(width: 12),
              Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Text(
                    'BhavyaUSBIP Portal',
                    style: TextStyle(
                      color: Colors.white,
                      fontSize: 20,
                      fontWeight: FontWeight.bold,
                      letterSpacing: 0.5,
                    ),
                  ),
                  if (isAdmin)
                    const Text(
                      'Admin Controller Mode',
                      style: TextStyle(
                        color: Color(0xFFF59E0B),
                        fontSize: 10,
                        fontWeight: FontWeight.bold,
                        letterSpacing: 1.0,
                      ),
                    ),
                ],
              ),
            ],
          ),
          Row(
            children: [
              if (isAdmin) ...[
                // ── Manage Users ──────────────────────────────────────────
                ElevatedButton.icon(
                  onPressed: () {
                    setState(() {
                      _isManagingUsers  = !_isManagingUsers;
                      _isManagingUpdate = false;
                    });
                  },
                  icon: Icon(
                    _isManagingUsers ? Icons.dns_outlined : Icons.people_outline,
                    size: 16,
                  ),
                  label: Text(_isManagingUsers ? 'Servers' : 'Manage Users'),
                  style: ElevatedButton.styleFrom(
                    backgroundColor: _isManagingUsers
                        ? const Color(0xFF6366F1)
                        : Colors.white.withOpacity(0.05),
                    foregroundColor: Colors.white,
                    side: BorderSide(
                      color: _isManagingUsers
                          ? const Color(0xFF818CF8).withOpacity(0.5)
                          : Colors.white.withOpacity(0.1),
                    ),
                    shape: RoundedRectangleBorder(
                      borderRadius: BorderRadius.circular(20),
                    ),
                    padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 10),
                  ),
                ),
                const SizedBox(width: 10),
                // ── Update Manager ────────────────────────────────────────
                ElevatedButton.icon(
                  onPressed: () {
                    setState(() {
                      _isManagingUpdate = !_isManagingUpdate;
                      _isManagingUsers  = false;
                    });
                  },
                  icon: Icon(
                    _isManagingUpdate
                        ? Icons.dns_outlined
                        : Icons.rocket_launch_rounded,
                    size: 16,
                  ),
                  label: Text(
                      _isManagingUpdate ? 'Back to Servers' : 'Update Manager'),
                  style: ElevatedButton.styleFrom(
                    backgroundColor: _isManagingUpdate
                        ? const Color(0xFF10B981)
                        : Colors.white.withOpacity(0.05),
                    foregroundColor: Colors.white,
                    side: BorderSide(
                      color: _isManagingUpdate
                          ? const Color(0xFF10B981).withOpacity(0.5)
                          : Colors.white.withOpacity(0.1),
                    ),
                    shape: RoundedRectangleBorder(
                      borderRadius: BorderRadius.circular(20),
                    ),
                    padding:
                        const EdgeInsets.symmetric(horizontal: 16, vertical: 10),
                  ),
                ),
                const SizedBox(width: 12),
              ],
              // ── Download Windows App & User Manual ───────────────────
              if (MediaQuery.of(context).size.width > 900) ...[
                ElevatedButton.icon(
                  onPressed: () => WebUtils.showDownloadDialog(context),
                  icon: const Icon(Icons.download_rounded, size: 16),
                  label: const Text('Download App'),
                  style: ElevatedButton.styleFrom(
                    backgroundColor: const Color(0xFF10B981).withOpacity(0.15),
                    foregroundColor: const Color(0xFF34D399),
                    side: BorderSide(
                      color: const Color(0xFF10B981).withOpacity(0.4),
                    ),
                    shape: RoundedRectangleBorder(
                      borderRadius: BorderRadius.circular(20),
                    ),
                    padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
                  ),
                ),
                const SizedBox(width: 8),
                ElevatedButton.icon(
                  onPressed: () => WebUtils.openManual(),
                  icon: const Icon(Icons.menu_book_rounded, size: 16),
                  label: const Text('User Manual'),
                  style: ElevatedButton.styleFrom(
                    backgroundColor: const Color(0xFF6366F1).withOpacity(0.15),
                    foregroundColor: const Color(0xFF818CF8),
                    side: BorderSide(
                      color: const Color(0xFF6366F1).withOpacity(0.4),
                    ),
                    shape: RoundedRectangleBorder(
                      borderRadius: BorderRadius.circular(20),
                    ),
                    padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
                  ),
                ),
                const SizedBox(width: 12),
              ] else ...[
                IconButton(
                  onPressed: () => WebUtils.showDownloadDialog(context),
                  tooltip: 'Download Windows App',
                  icon: const Icon(Icons.download_rounded, color: Color(0xFF34D399), size: 20),
                  style: IconButton.styleFrom(
                    backgroundColor: const Color(0xFF10B981).withOpacity(0.12),
                    padding: const EdgeInsets.all(10),
                  ),
                ),
                const SizedBox(width: 8),
                IconButton(
                  onPressed: () => WebUtils.openManual(),
                  tooltip: 'User Manual (हिंदी)',
                  icon: const Icon(Icons.menu_book_rounded, color: Color(0xFF818CF8), size: 20),
                  style: IconButton.styleFrom(
                    backgroundColor: const Color(0xFF6366F1).withOpacity(0.12),
                    padding: const EdgeInsets.all(10),
                  ),
                ),
                const SizedBox(width: 12),
              ],
              // User Status
              Container(
                padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 6),
                decoration: BoxDecoration(
                  color: Colors.white.withOpacity(0.04),
                  borderRadius: BorderRadius.circular(20),
                  border: Border.all(color: Colors.white.withOpacity(0.06)),
                ),
                child: Row(
                  children: [
                    const Icon(Icons.account_circle_outlined, size: 16, color: Colors.white70),
                    const SizedBox(width: 8),
                    Text(
                      email,
                      style: const TextStyle(
                        color: Colors.white70,
                        fontSize: 13,
                        fontWeight: FontWeight.w500,
                      ),
                    ),
                  ],
                ),
              ),
              const SizedBox(width: 12),
              // Logout Button
              IconButton(
                onPressed: _logout,
                tooltip: 'Sign Out',
                icon: const Icon(Icons.logout, color: Colors.redAccent, size: 20),
                style: IconButton.styleFrom(
                  backgroundColor: Colors.redAccent.withOpacity(0.08),
                  padding: const EdgeInsets.all(10),
                ),
              ),
            ],
          ),
        ],
      ),
    );
  }

  Widget _buildEmptyState() {
    return Center(
      child: Container(
        padding: const EdgeInsets.all(32),
        margin: const EdgeInsets.all(24),
        decoration: BoxDecoration(
          color: Colors.white.withOpacity(0.02),
          borderRadius: BorderRadius.circular(24),
          border: Border.all(color: Colors.white.withOpacity(0.05)),
        ),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(
              Icons.computer,
              size: 64,
              color: Colors.white.withOpacity(0.2),
            ),
            const SizedBox(height: 20),
            const Text(
              'No Servers Registered',
              style: TextStyle(
                color: Colors.white,
                fontSize: 20,
                fontWeight: FontWeight.bold,
              ),
            ),
            const SizedBox(height: 8),
            Text(
              'Run the server agent on your PC to register it here.',
              textAlign: TextAlign.center,
              style: TextStyle(
                color: Colors.white.withOpacity(0.5),
                fontSize: 14,
              ),
            ),
            const SizedBox(height: 24),
            Wrap(
              spacing: 12,
              runSpacing: 10,
              alignment: WrapAlignment.center,
              children: [
                ElevatedButton.icon(
                  onPressed: () => WebUtils.showDownloadDialog(context),
                  icon: const Icon(Icons.download_rounded, size: 18),
                  label: const Text('Download Windows App'),
                  style: ElevatedButton.styleFrom(
                    backgroundColor: const Color(0xFF10B981),
                    foregroundColor: Colors.white,
                    padding: const EdgeInsets.symmetric(horizontal: 20, vertical: 14),
                    shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
                  ),
                ),
                OutlinedButton.icon(
                  onPressed: () => WebUtils.openManual(),
                  icon: const Icon(Icons.menu_book_rounded, size: 18),
                  label: const Text('User Manual (हिंदी)'),
                  style: OutlinedButton.styleFrom(
                    foregroundColor: const Color(0xFF818CF8),
                    side: const BorderSide(color: Color(0xFF818CF8)),
                    padding: const EdgeInsets.symmetric(horizontal: 18, vertical: 14),
                    shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
                  ),
                ),
              ],
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildSidebar(List<ServerComputer> computers, ServerComputer? activeComputer, bool isAdmin) {
    return Container(
      decoration: BoxDecoration(
        color: Colors.black.withOpacity(0.1),
        border: Border(
          right: BorderSide(
            color: Colors.white.withOpacity(0.05),
            width: 1,
          ),
        ),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Padding(
            padding: const EdgeInsets.only(left: 20, top: 20, bottom: 12),
            child: Text(
              isAdmin ? 'ALL USER SERVERS' : 'YOUR SERVERS',
              style: const TextStyle(
                color: Colors.white54,
                fontSize: 11,
                fontWeight: FontWeight.w800,
                letterSpacing: 1.5,
              ),
            ),
          ),
          Expanded(
            child: ListView.builder(
              itemCount: computers.length,
              padding: const EdgeInsets.symmetric(horizontal: 12),
              itemBuilder: (context, index) {
                final comp = computers[index];
                final isSelected = comp.id == activeComputer?.id;
                final online = _isComputerOnline(comp);
                
                return Padding(
                  padding: const EdgeInsets.only(bottom: 8.0),
                  child: InkWell(
                    onTap: () {
                      setState(() {
                        _selectedComputerId = comp.id;
                      });
                    },
                    borderRadius: BorderRadius.circular(12),
                    child: Container(
                      padding: const EdgeInsets.all(14),
                      decoration: BoxDecoration(
                        color: isSelected
                            ? Colors.white.withOpacity(0.06)
                            : Colors.transparent,
                        borderRadius: BorderRadius.circular(12),
                        border: Border.all(
                          color: isSelected
                              ? const Color(0xFF6366F1).withOpacity(0.3)
                              : Colors.transparent,
                          width: 1,
                        ),
                      ),
                      child: Row(
                        children: [
                          // Status indicator dot
                          Container(
                            width: 8,
                            height: 8,
                            decoration: BoxDecoration(
                              shape: BoxShape.circle,
                              color: online ? const Color(0xFF10B981) : Colors.grey,
                              boxShadow: online ? [
                                BoxShadow(
                                  color: const Color(0xFF10B981).withOpacity(0.4),
                                  blurRadius: 6,
                                  spreadRadius: 1,
                                )
                              ] : null,
                            ),
                          ),
                          const SizedBox(width: 14),
                          Expanded(
                            child: Column(
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                Text(
                                  comp.name,
                                  style: TextStyle(
                                    color: isSelected ? Colors.white : Colors.white70,
                                    fontWeight: isSelected ? FontWeight.bold : FontWeight.normal,
                                    fontSize: 15,
                                  ),
                                ),
                                const SizedBox(height: 4),
                                Text(
                                  comp.hostname,
                                  style: TextStyle(
                                    color: Colors.white.withOpacity(0.4),
                                    fontSize: 12,
                                  ),
                                ),
                                if (isAdmin) ...[
                                  const SizedBox(height: 4),
                                  Text(
                                    'Owner: ${_getComputerOwner(comp.id)}',
                                    maxLines: 1,
                                    overflow: TextOverflow.ellipsis,
                                    style: TextStyle(
                                      color: const Color(0xFF818CF8).withOpacity(0.8),
                                      fontSize: 11,
                                      fontWeight: FontWeight.w600,
                                    ),
                                  ),
                                ],
                              ],
                            ),
                          ),
                          Icon(
                            Icons.chevron_right,
                            color: isSelected ? Colors.white54 : Colors.white24,
                            size: 18,
                          ),
                        ],
                      ),
                    ),
                  ),
                );
              },
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildMainPanel(ServerComputer computer, List<UsbDevice> devices, bool isAdmin) {
    final online = _isComputerOnline(computer);

    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        // Server Details Header Panel
        Container(
          padding: const EdgeInsets.all(24),
          decoration: BoxDecoration(
            color: Colors.white.withOpacity(0.01),
            border: Border(
              bottom: BorderSide(
                color: Colors.white.withOpacity(0.03),
                width: 1,
              ),
            ),
          ),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Row(
                mainAxisAlignment: MainAxisAlignment.spaceBetween,
                children: [
                  Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Row(
                        children: [
                          Text(
                            computer.name,
                            style: const TextStyle(
                              color: Colors.white,
                              fontSize: 24,
                              fontWeight: FontWeight.bold,
                            ),
                          ),
                          const SizedBox(width: 12),
                          IconButton(
                            onPressed: () => _deleteComputer(computer.id, computer.name),
                            icon: const Icon(Icons.delete_outline, color: Colors.redAccent, size: 20),
                            tooltip: 'Delete Server from Database',
                            style: IconButton.styleFrom(
                              backgroundColor: Colors.redAccent.withOpacity(0.08),
                              padding: const EdgeInsets.all(8),
                            ),
                          ),
                        ],
                      ),
                      const SizedBox(height: 4),
                      Row(
                        children: [
                          Container(
                            width: 8,
                            height: 8,
                            decoration: BoxDecoration(
                              shape: BoxShape.circle,
                              color: online ? const Color(0xFF10B981) : Colors.grey,
                            ),
                          ),
                          const SizedBox(width: 8),
                          Text(
                            online ? 'Online' : 'Offline',
                            style: TextStyle(
                              color: online ? const Color(0xFF10B981) : Colors.grey,
                              fontSize: 13,
                              fontWeight: FontWeight.w600,
                            ),
                          ),
                        ],
                      ),
                    ],
                  ),
                ],
              ),
              const SizedBox(height: 16),
              // Meta Details Row
              Wrap(
                spacing: 24,
                runSpacing: 12,
                children: [
                  if (isAdmin)
                    _buildMetaBadge(Icons.person_outline, 'Owner Account', _getComputerOwner(computer.id)),
                  _buildMetaBadge(Icons.dns, 'Hostname', computer.hostname),
                  _buildMetaBadge(Icons.network_ping, 'Local IP', computer.localIp.isNotEmpty ? computer.localIp : 'N/A'),
                  _buildMetaBadge(Icons.cloud, 'Tunnel Address', computer.tunnelAddress.isNotEmpty ? computer.tunnelAddress : 'LAN Only'),
                  _buildMetaBadge(Icons.laptop_windows, 'OS Version', computer.os),
                  if (computer.version.isNotEmpty)
                    _buildMetaBadge(Icons.verified, 'Client Version', 'v${computer.version}'),
                ],
              ),
            ],
          ),
        ),

        // USB Devices Title
        const Padding(
          padding: EdgeInsets.only(left: 24, top: 20, bottom: 12),
          child: Text(
            'USB DEVICES',
            style: TextStyle(
              color: Colors.white54,
              fontSize: 11,
              fontWeight: FontWeight.w800,
              letterSpacing: 1.5,
            ),
          ),
        ),

        // USB Devices Content Grid/List
        Expanded(
          child: !online
              ? _buildOfflineWarning()
              : devices.isEmpty
                  ? _buildNoDevicesState()
                  : GridView.builder(
                      padding: const EdgeInsets.all(24),
                      gridDelegate: const SliverGridDelegateWithMaxCrossAxisExtent(
                        maxCrossAxisExtent: 380,
                        mainAxisExtent: 220,
                        crossAxisSpacing: 20,
                        mainAxisSpacing: 20,
                      ),
                      itemCount: devices.length,
                      itemBuilder: (context, index) {
                        return _buildUsbDeviceCard(computer.id, devices[index]);
                      },
                    ),
        ),
      ],
    );
  }

  Widget _buildMetaBadge(IconData icon, String label, String value) {
    return Row(
      mainAxisSize: MainAxisSize.min,
      children: [
        Icon(icon, size: 15, color: Colors.white38),
        const SizedBox(width: 8),
        Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(
              label,
              style: const TextStyle(color: Colors.white38, fontSize: 10),
            ),
            Text(
              value,
              style: const TextStyle(color: Colors.white70, fontSize: 12, fontWeight: FontWeight.bold),
            ),
          ],
        ),
      ],
    );
  }

  Widget _buildOfflineWarning() {
    return Center(
      child: Column(
        mainAxisAlignment: MainAxisAlignment.center,
        children: [
          Icon(
            Icons.wifi_off,
            size: 48,
            color: Colors.white.withOpacity(0.2),
          ),
          const SizedBox(height: 16),
          const Text(
            'Server is Offline',
            style: TextStyle(
              color: Colors.white70,
              fontSize: 18,
              fontWeight: FontWeight.bold,
            ),
          ),
          const SizedBox(height: 6),
          Text(
            'Connect commands can only be sent when the server agent is running.',
            style: TextStyle(
              color: Colors.white.withOpacity(0.4),
              fontSize: 13,
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildNoDevicesState() {
    return Center(
      child: Column(
        mainAxisAlignment: MainAxisAlignment.center,
        children: [
          Icon(
            Icons.usb,
            size: 48,
            color: Colors.white.withOpacity(0.2),
          ),
          const SizedBox(height: 16),
          const Text(
            'No USB Devices Shared',
            style: TextStyle(
              color: Colors.white70,
              fontSize: 16,
              fontWeight: FontWeight.bold,
            ),
          ),
          const SizedBox(height: 6),
          Text(
            'Connect devices to the server to list them here.',
            style: TextStyle(
              color: Colors.white.withOpacity(0.4),
              fontSize: 13,
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildUsbDeviceCard(String compId, UsbDevice dev) {
    final isPending = dev.commandStatus == 'pending';
    final isError = dev.commandStatus == 'error';

    // Status mapping to colors and badges
    Color statusColor;
    String statusText;
    IconData statusIcon;

    if (isPending) {
      statusColor = const Color(0xFFF59E0B); // Amber
      statusText = 'Processing...';
      statusIcon = Icons.hourglass_empty;
    } else if (isError) {
      statusColor = Colors.redAccent;
      statusText = 'Error';
      statusIcon = Icons.warning_amber;
    } else if (dev.status == 'in_use') {
      statusColor = const Color(0xFF3B82F6); // Blue
      statusText = 'Connected';
      statusIcon = Icons.check_circle;
    } else if (dev.status == 'shared') {
      statusColor = const Color(0xFFA855F7); // Purple
      statusText = dev.allowedClientId.isEmpty ? 'Disabled on Server' : 'Ready';
      statusIcon = Icons.share;
    } else {
      statusColor = const Color(0xFF10B981); // Emerald
      statusText = 'Available';
      statusIcon = Icons.radio_button_checked;
    }

    return Container(
      decoration: BoxDecoration(
        color: Colors.white.withOpacity(0.02),
        borderRadius: BorderRadius.circular(20),
        border: Border.all(
          color: isPending 
              ? const Color(0xFFF59E0B).withOpacity(0.3)
              : Colors.white.withOpacity(0.06),
          width: 1,
        ),
      ),
      padding: const EdgeInsets.all(18),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          // Device title & VID/PID
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Container(
                padding: const EdgeInsets.all(10),
                decoration: BoxDecoration(
                  color: statusColor.withOpacity(0.08),
                  shape: BoxShape.circle,
                ),
                child: Icon(
                  Icons.usb,
                  color: statusColor,
                  size: 20,
                ),
              ),
              const SizedBox(width: 12),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      dev.name,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(
                        color: Colors.white,
                        fontWeight: FontWeight.bold,
                        fontSize: 15,
                      ),
                    ),
                    const SizedBox(height: 4),
                    if (dev.allowedClientId.isNotEmpty)
                      Text('Windows PC · ${dev.allowedClientName}',
                          style: const TextStyle(color: Color(0xFF5EEAD4), fontSize: 13)),
                    Text(
                      'Bus: ${dev.busId} | ID: ${dev.vidPid}',
                      style: TextStyle(
                        color: Colors.white.withOpacity(0.4),
                        fontSize: 12,
                      ),
                    ),
                  ],
                ),
              ),
            ],
          ),
          const Spacer(),

          // Status Badge
          Container(
            padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 5),
            decoration: BoxDecoration(
              color: statusColor.withOpacity(0.08),
              borderRadius: BorderRadius.circular(30),
              border: Border.all(color: statusColor.withOpacity(0.15)),
            ),
            child: Row(
              mainAxisSize: MainAxisSize.min,
              children: [
                if (isPending)
                  const Padding(
                    padding: EdgeInsets.only(right: 6.0),
                    child: SizedBox(
                      width: 10,
                      height: 10,
                      child: CircularProgressIndicator(
                        strokeWidth: 1.5,
                        valueColor: AlwaysStoppedAnimation<Color>(Color(0xFFF59E0B)),
                      ),
                    ),
                  )
                else
                  Icon(statusIcon, color: statusColor, size: 10),
                const SizedBox(width: 6),
                Text(
                  statusText,
                  style: TextStyle(
                    color: statusColor,
                    fontSize: 11,
                    fontWeight: FontWeight.w700,
                  ),
                ),
              ],
            ),
          ),
          const SizedBox(height: 14),

          // Primary and Secondary Actions
          Row(
            children: [
              // Primary Action: Connect/Disconnect
              Expanded(
                child: dev.status == 'in_use' || (dev.command == 'connect' && !isError && dev.status != 'available')
                    ? ElevatedButton(
                        onPressed: isPending
                            ? null
                            : () => _sendDeviceCommand(compId, dev, 'disconnect'),
                        style: ElevatedButton.styleFrom(
                          backgroundColor: const Color(0xFFEF4444).withOpacity(0.15),
                          foregroundColor: const Color(0xFFFCA5A5),
                          side: BorderSide(color: const Color(0xFFEF4444).withOpacity(0.3)),
                          shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
                          padding: const EdgeInsets.symmetric(vertical: 12),
                          elevation: 0,
                        ),
                        child: const Text('Disconnect', style: TextStyle(fontWeight: FontWeight.bold, fontSize: 13)),
                      )
                    : ElevatedButton(
                        onPressed: isPending
                            ? null
                            : () => _sendDeviceCommand(compId, dev, 'connect'),
                        style: ElevatedButton.styleFrom(
                          backgroundColor: const Color(0xFF10B981), // Emerald
                          foregroundColor: Colors.white,
                          shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
                          padding: const EdgeInsets.symmetric(vertical: 12),
                          elevation: 2,
                        ),
                        child: const Text('Connect', style: TextStyle(fontWeight: FontWeight.bold, fontSize: 13)),
                      ),
              ),
              const SizedBox(width: 10),

              // Secondary Action: Disable/Enable on Server
              if (dev.allowedClientId.isNotEmpty)
                const SizedBox.shrink()
              else if (dev.status == 'shared')
                OutlinedButton(
                  onPressed: isPending
                      ? null
                      : () => _sendDeviceCommand(compId, dev, 'enable_on_server'),
                  style: OutlinedButton.styleFrom(
                    side: BorderSide(color: Colors.white.withOpacity(0.15)),
                    foregroundColor: Colors.white70,
                    shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
                    padding: const EdgeInsets.symmetric(vertical: 12, horizontal: 12),
                  ),
                  child: const Text('Enable on Server', style: TextStyle(fontWeight: FontWeight.bold, fontSize: 12)),
                )
              else
                OutlinedButton(
                  onPressed: isPending
                      ? null
                      : () => _sendDeviceCommand(compId, dev, 'disable_on_server'),
                  style: OutlinedButton.styleFrom(
                    side: BorderSide(color: const Color(0xFFF59E0B).withOpacity(0.3)),
                    foregroundColor: const Color(0xFFFBBF24),
                    shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
                    padding: const EdgeInsets.symmetric(vertical: 12, horizontal: 12),
                  ),
                  child: const Text('Disable on Server', style: TextStyle(fontWeight: FontWeight.bold, fontSize: 12)),
                ),
            ],
          ),
        ],
      ),
    );
  }

  Future<void> _setUserDisabledStatus(String uid, bool disabled) async {
    try {
      final db = FirebaseDatabase.instanceFor(
        app: Firebase.app(),
        databaseURL: Firebase.app().options.databaseURL,
      );
      await db.ref('users/$uid/disabled').set(disabled);
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(
            content: Text(disabled ? 'Account disabled' : 'Account enabled'),
            backgroundColor: disabled ? Colors.redAccent : const Color(0xFF10B981),
          ),
        );
      }
    } catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('Failed to update status: $e'), backgroundColor: Colors.redAccent),
        );
      }
    }
  }

  Future<void> _deleteUserData(String uid, String email) async {
    final confirm = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        backgroundColor: const Color(0xFF1E293B),
        title: const Text('Delete User Data', style: TextStyle(color: Colors.white, fontWeight: FontWeight.bold)),
        content: Text('Are you sure you want to delete all data for user "$email"?\nThis will remove their profile and all registered servers. This action cannot be undone.', style: const TextStyle(color: Colors.white70)),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(context, false),
            child: const Text('Cancel', style: TextStyle(color: Colors.white54)),
          ),
          TextButton(
            onPressed: () => Navigator.pop(context, true),
            style: TextButton.styleFrom(foregroundColor: Colors.redAccent),
            child: const Text('Delete All Data'),
          ),
        ],
      ),
    );

    if (confirm == true) {
      try {
        final db = FirebaseDatabase.instanceFor(
          app: Firebase.app(),
          databaseURL: Firebase.app().options.databaseURL,
        );
        await db.ref('users/$uid').remove();
        if (mounted) {
          ScaffoldMessenger.of(context).showSnackBar(
            SnackBar(content: Text('User data for "$email" has been deleted.'), backgroundColor: Colors.redAccent),
          );
        }
      } catch (e) {
        if (mounted) {
          ScaffoldMessenger.of(context).showSnackBar(
            SnackBar(content: Text('Failed to delete user data: $e'), backgroundColor: Colors.redAccent),
          );
        }
      }
    }
  }

  Widget _buildUserManagementView(List<UserAccount> users) {
    final totalUsers = users.length;
    final activeUsers = users.where((u) => !u.disabled).length;
    final disabledUsers = users.where((u) => u.disabled).length;
    final totalServers = users.fold<int>(0, (sum, u) => sum + u.serversCount);

    final filteredUsers = users.where((u) {
      if (_userSearchQuery.isEmpty) return true;
      return u.email.toLowerCase().contains(_userSearchQuery) ||
          u.uid.toLowerCase().contains(_userSearchQuery);
    }).toList();

    return Padding(
      padding: const EdgeInsets.all(24.0),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          // Stats Row
          Wrap(
            spacing: 16,
            runSpacing: 16,
            children: [
              _buildStatCard('Total Users', totalUsers.toString(), Icons.people, const Color(0xFF6366F1)),
              _buildStatCard('Active Accounts', activeUsers.toString(), Icons.check_circle, const Color(0xFF10B981)),
              _buildStatCard('Disabled Accounts', disabledUsers.toString(), Icons.block, Colors.redAccent),
              _buildStatCard('Total Servers', totalServers.toString(), Icons.dns, const Color(0xFFF59E0B)),
            ],
          ),
          const SizedBox(height: 24),
          
          // Search & Title Row
          Row(
            mainAxisAlignment: MainAxisAlignment.spaceBetween,
            children: [
              const Text(
                'USER ACCOUNTS',
                style: TextStyle(
                  color: Colors.white54,
                  fontSize: 11,
                  fontWeight: FontWeight.w800,
                  letterSpacing: 1.5,
                ),
              ),
              const SizedBox(width: 24),
              Expanded(
                child: ConstrainedBox(
                  constraints: const BoxConstraints(maxWidth: 400),
                  child: TextField(
                    onChanged: (val) {
                      setState(() {
                        _userSearchQuery = val.trim().toLowerCase();
                      });
                    },
                    style: const TextStyle(color: Colors.white, fontSize: 14),
                    decoration: InputDecoration(
                      hintText: 'Search by email or UID...',
                      prefixIcon: const Icon(Icons.search, color: Colors.white38, size: 18),
                      filled: true,
                      fillColor: Colors.white.withOpacity(0.02),
                      contentPadding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
                      enabledBorder: OutlineInputBorder(
                        borderRadius: BorderRadius.circular(12),
                        borderSide: BorderSide(color: Colors.white.withOpacity(0.08)),
                      ),
                      focusedBorder: OutlineInputBorder(
                        borderRadius: BorderRadius.circular(12),
                        borderSide: const BorderSide(color: Color(0xFF6366F1), width: 1.5),
                      ),
                    ),
                  ),
                ),
              ),
            ],
          ),
          const SizedBox(height: 16),
          
          // Users List
          Expanded(
            child: filteredUsers.isEmpty
                ? Center(
                    child: Text(
                      'No matching users found',
                      style: TextStyle(color: Colors.white.withOpacity(0.4)),
                    ),
                  )
                : GridView.builder(
                    gridDelegate: const SliverGridDelegateWithMaxCrossAxisExtent(
                      maxCrossAxisExtent: 400,
                      mainAxisExtent: 180,
                      crossAxisSpacing: 16,
                      mainAxisSpacing: 16,
                    ),
                    itemCount: filteredUsers.length,
                    itemBuilder: (context, index) {
                      return _buildUserAccountCard(filteredUsers[index]);
                    },
                  ),
          ),
        ],
      ),
    );
  }

  Widget _buildStatCard(String title, String value, IconData icon, Color color) {
    return Container(
      width: 220,
      padding: const EdgeInsets.all(16),
      decoration: BoxDecoration(
        color: Colors.white.withOpacity(0.02),
        borderRadius: BorderRadius.circular(16),
        border: Border.all(color: Colors.white.withOpacity(0.06)),
      ),
      child: Row(
        children: [
          Container(
            padding: const EdgeInsets.all(10),
            decoration: BoxDecoration(
              color: color.withOpacity(0.1),
              shape: BoxShape.circle,
            ),
            child: Icon(icon, color: color, size: 20),
          ),
          const SizedBox(width: 14),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  title,
                  style: TextStyle(color: Colors.white.withOpacity(0.5), fontSize: 11, fontWeight: FontWeight.w600),
                ),
                const SizedBox(height: 4),
                Text(
                  value,
                  style: const TextStyle(color: Colors.white, fontSize: 20, fontWeight: FontWeight.bold),
                ),
              ],
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildUserAccountCard(UserAccount u) {
    final statusColor = u.disabled ? Colors.redAccent : const Color(0xFF10B981);
    final statusText = u.disabled ? 'Disabled' : 'Active';

    return Container(
      decoration: BoxDecoration(
        color: Colors.white.withOpacity(0.02),
        borderRadius: BorderRadius.circular(20),
        border: Border.all(
          color: u.disabled 
              ? Colors.redAccent.withOpacity(0.2) 
              : Colors.white.withOpacity(0.06),
        ),
      ),
      padding: const EdgeInsets.all(16),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            mainAxisAlignment: MainAxisAlignment.spaceBetween,
            children: [
              Expanded(
                child: Text(
                  u.email,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: const TextStyle(color: Colors.white, fontWeight: FontWeight.bold, fontSize: 15),
                ),
              ),
              const SizedBox(width: 8),
              Container(
                padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
                decoration: BoxDecoration(
                  color: statusColor.withOpacity(0.08),
                  borderRadius: BorderRadius.circular(12),
                  border: Border.all(color: statusColor.withOpacity(0.15)),
                ),
                child: Text(
                  statusText,
                  style: TextStyle(color: statusColor, fontSize: 10, fontWeight: FontWeight.bold),
                ),
              ),
            ],
          ),
          const SizedBox(height: 6),
          SelectableText(
            'UID: ${u.uid}',
            style: TextStyle(color: Colors.white.withOpacity(0.3), fontSize: 11, fontFamily: 'monospace'),
          ),
          const SizedBox(height: 6),
          Row(
            children: [
              Icon(Icons.dns, size: 13, color: Colors.white.withOpacity(0.4)),
              const SizedBox(width: 6),
              Text(
                '${u.serversCount} registered servers',
                style: TextStyle(color: Colors.white.withOpacity(0.5), fontSize: 12),
              ),
            ],
          ),
          const Spacer(),
          Row(
            mainAxisAlignment: MainAxisAlignment.end,
            children: [
              // Disable / Enable Button
              TextButton.icon(
                onPressed: () => _setUserDisabledStatus(u.uid, !u.disabled),
                icon: Icon(
                  u.disabled ? Icons.check_circle_outline : Icons.block,
                  size: 14,
                ),
                label: Text(u.disabled ? 'Enable' : 'Disable', style: const TextStyle(fontSize: 12)),
                style: TextButton.styleFrom(
                  foregroundColor: u.disabled ? const Color(0xFF10B981) : Colors.redAccent,
                  padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 6),
                  backgroundColor: u.disabled 
                      ? const Color(0xFF10B981).withOpacity(0.08)
                      : Colors.redAccent.withOpacity(0.08),
                  shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(8)),
                ),
              ),
              const SizedBox(width: 8),
              // Delete Data Button
              IconButton(
                onPressed: () => _deleteUserData(u.uid, u.email),
                icon: const Icon(Icons.delete_outline, size: 16),
                tooltip: 'Delete User Data',
                style: IconButton.styleFrom(
                  foregroundColor: Colors.white38,
                  hoverColor: Colors.redAccent.withOpacity(0.1),
                  padding: const EdgeInsets.all(8),
                  shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(8)),
                ),
              ),
            ],
          ),
        ],
      ),
    );
  }
}

class UserAccount {
  final String uid;
  final String email;
  final bool disabled;
  final int serversCount;

  UserAccount({
    required this.uid,
    required this.email,
    required this.disabled,
    required this.serversCount,
  });
}
