import 'dart:async';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

void main() => runApp(const ServerApp());

const _navy = Color(0xff102639);
const _teal = Color(0xff006f65);

class ServerApp extends StatelessWidget {
  const ServerApp({super.key});

  @override
  Widget build(BuildContext context) => MaterialApp(
    title: 'BhavyaUSBIP',
    debugShowCheckedModeBanner: false,
    theme: ThemeData(
      colorScheme: ColorScheme.fromSeed(seedColor: _teal, primary: _teal),
      scaffoldBackgroundColor: const Color(0xfff2f5f7),
      inputDecorationTheme: const InputDecorationTheme(
        border: OutlineInputBorder(),
        filled: true,
        fillColor: Colors.white,
      ),
      filledButtonTheme: FilledButtonThemeData(
        style: FilledButton.styleFrom(
          minimumSize: const Size(0, 48),
          shape: RoundedRectangleBorder(
            borderRadius: BorderRadius.circular(12),
          ),
        ),
      ),
    ),
    home: const ServerScreen(),
  );
}

class ServerScreen extends StatefulWidget {
  const ServerScreen({super.key});
  @override
  State<ServerScreen> createState() => _ServerScreenState();
}

class _ServerScreenState extends State<ServerScreen> {
  static const channel = MethodChannel('bhavya/usb');
  final email = TextEditingController();
  final password = TextEditingController();
  final name = TextEditingController();
  Map state = {};
  String? pc, ip;
  String error = '';
  bool busy = false;
  bool internet = false;
  Timer? timer;

  @override
  void initState() {
    super.initState();
    poll();
    timer = Timer.periodic(const Duration(seconds: 2), (_) => poll());
  }

  Future<void> poll() async {
    try {
      final next = await channel.invokeMapMethod('snapshot');
      if (!mounted || next == null) return;
      setState(() {
        if (state.isEmpty) name.text = next['name'];
        state = next;
        final pcs = state['pcs'] as List;
        final ips = state['ips'] as List;
        if (!pcs.any((p) => p['id'] == pc)) pc = null;
        if (!ips.contains(ip)) ip = ips.isEmpty ? null : ips.first;
      });
    } on PlatformException catch (e) {
      if (mounted) {
        setState(() => error = e.message ?? 'Unable to read USB status.');
      }
    }
  }

  Future<void> action(String method, [Map? args]) async {
    if (busy) return;
    setState(() {
      busy = true;
      error = '';
    });
    try {
      await channel.invokeMethod(method, args);
      if (!mounted) return;
      if (method == 'login') password.clear();
      if (method == 'logout') pc = null;
      await poll();
    } on PlatformException catch (e) {
      error = e.message ?? 'Please retry.';
    } finally {
      if (mounted) setState(() => busy = false);
    }
  }

  @override
  void dispose() {
    timer?.cancel();
    email.dispose();
    password.dispose();
    name.dispose();
    super.dispose();
  }

  Widget title(String text) => Padding(
    padding: const EdgeInsets.only(top: 24, bottom: 12),
    child: Text(
      text,
      style: const TextStyle(
        color: _navy,
        fontSize: 19,
        fontWeight: FontWeight.bold,
      ),
    ),
  );

  List<Widget> login() => [
    title('Sign in to share USB devices'),
    const Text('Use the same account as your Windows agent and web dashboard.'),
    const SizedBox(height: 20),
    TextField(
      controller: email,
      keyboardType: TextInputType.emailAddress,
      autocorrect: false,
      decoration: const InputDecoration(labelText: 'Email'),
    ),
    const SizedBox(height: 12),
    TextField(
      controller: password,
      obscureText: true,
      enableSuggestions: false,
      autocorrect: false,
      decoration: const InputDecoration(labelText: 'Password'),
    ),
    const SizedBox(height: 16),
    FilledButton(
      onPressed: busy
          ? null
          : () => action('login', {
              'email': email.text.trim(),
              'password': password.text,
            }),
      child: const Text('Sign in'),
    ),
  ];

  List<Widget> setup() {
    final pcs = state['pcs'] as List;
    final ips = state['ips'] as List;
    return [
      title('Server settings'),
      TextField(
        controller: name,
        maxLength: 50,
        decoration: const InputDecoration(
          labelText: 'Server name',
          counterText: '',
        ),
      ),
      const SizedBox(height: 16),
      SwitchListTile.adaptive(
        contentPadding: EdgeInsets.zero,
        title: const Text('Internet via Cloudflare'),
        subtitle: Text(
          internet
              ? 'Uses your Windows PC tunnel (no DNS wait)'
              : 'Direct LAN connection',
        ),
        value: internet,
        onChanged: busy ? null : (value) => setState(() => internet = value),
      ),
      if (!internet && ips.isEmpty)
        const Text('Connect to Wi-Fi, Ethernet or a private VPN to start.')
      else if (!internet)
        DropdownButtonFormField<String>(
          key: ValueKey(ip),
          initialValue: ip,
          decoration: const InputDecoration(
            labelText: 'Android network address',
          ),
          items: [
            for (final address in ips)
              DropdownMenuItem(value: address as String, child: Text(address)),
          ],
          onChanged: (value) => setState(() => ip = value),
        ),
      Row(
        children: [
          Expanded(child: title('Allow one Windows PC')),
          IconButton(
            tooltip: 'Refresh PCs',
            icon: const Icon(Icons.refresh),
            onPressed: busy ? null : () => action('refresh'),
          ),
        ],
      ),
      if (pcs.isEmpty)
        const Text('Open the Windows agent, sign in and refresh this list.'),
      for (final p in pcs)
        Card(
          elevation: 0,
          color: pc == p['id'] ? const Color(0xffd3f2ec) : Colors.white,
          child: ListTile(
            onTap: busy ? null : () => setState(() => pc = p['id']),
            leading: const Icon(Icons.desktop_windows_outlined),
            title: Text(p['name']),
            subtitle: Text(
              internet
                  ? (p['engine'] == 'bhavyawire'
                      ? ((p['tunnel'] ?? '').toString().isNotEmpty
                          ? "${p['ip']}  ·  PC tunnel ready"
                          : "${p['ip']}  ·  BhavyaWire LAN ready")
                      : "${p['ip']}  ·  Use BhavyaWire on PC")
                  : p['ip'],
            ),
            trailing: Icon(
              pc == p['id'] ? Icons.check_circle : Icons.circle_outlined,
              color: _teal,
            ),
          ),
        ),
      const SizedBox(height: 16),
      Text(
        internet
            ? 'Android connects outbound through the selected Windows PC\'s active tunnel. Keep your account and device IDs private.'
            : 'Only use a trusted network. USB/IP traffic is unencrypted. Verify the PC address before sharing.',
      ),
      const SizedBox(height: 14),
      FilledButton.icon(
        onPressed:
            busy ||
                pc == null ||
                (!internet && ip == null) ||
                state['starting'] == true
            ? null
            : () => action('start', {
                'id': pc,
                'ip': ip,
                'name': name.text,
                'internet': internet,
              }),
        icon: const Icon(Icons.play_arrow),
        label: const Text('Start server'),
      ),
      TextButton(
        onPressed: busy || state['starting'] == true
            ? null
            : () => action('logout'),
        child: const Text('Sign out'),
      ),
    ];
  }

  List<Widget> devices() => [
    title('USB devices'),
    if (state['devices'].isEmpty)
      const Card(
        elevation: 0,
        color: Colors.white,
        child: Padding(
          padding: EdgeInsets.all(24),
          child: Column(
            children: [
              Icon(Icons.usb_rounded, size: 40, color: _teal),
              SizedBox(height: 12),
              Text('Plug a device into the USB OTG adapter.'),
            ],
          ),
        ),
      ),
    for (final d in state['devices']) device(d),
    const SizedBox(height: 12),
    const Text(
      'Share a device here, then select Connect in Windows or the dashboard. Stop sharing to remove access.',
    ),
    const SizedBox(height: 22),
    OutlinedButton.icon(
      onPressed: busy ? null : () => action('stop'),
      icon: const Icon(Icons.stop_circle_outlined),
      label: const Text('Stop server'),
    ),
  ];

  Widget device(Map d) {
    const labels = {
      'private': 'Private',
      'pending': 'Waiting for permission',
      'shared': 'Ready',
      'in_use': 'Connected',
      'available': 'Paused',
    };
    final shared = d['state'] != 'private';
    return Card(
      elevation: 0,
      color: Colors.white,
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(
              d['name'],
              style: const TextStyle(fontWeight: FontWeight.bold, fontSize: 17),
            ),
            Text("${d['vid']}  ·  Bus ${d['bus']}"),
            const SizedBox(height: 10),
            Wrap(
              spacing: 12,
              crossAxisAlignment: WrapCrossAlignment.center,
              children: [
                Text(
                  labels[d['state']] ?? '',
                  style: const TextStyle(color: _teal),
                ),
                FilledButton.tonal(
                  onPressed: busy
                      ? null
                      : () => action(shared ? 'revoke' : 'share', {
                          'id': d['id'],
                        }),
                  child: Text(shared ? 'Stop sharing' : 'Share'),
                ),
              ],
            ),
          ],
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final active = state['active'] == true;
    final signedIn = (state['email'] ?? '').isNotEmpty;
    final notice = error.isEmpty ? state['message'] ?? '' : error;
    return Scaffold(
      body: SafeArea(
        child: Center(
          child: ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: 580),
            child: ListView(
              padding: const EdgeInsets.all(20),
              children: [
                Container(
                  padding: const EdgeInsets.all(22),
                  decoration: BoxDecoration(
                    color: _navy,
                    borderRadius: BorderRadius.circular(20),
                  ),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      const Row(
                        children: [
                          Icon(Icons.usb, color: Color(0xff66e0c6)),
                          SizedBox(width: 8),
                          Text(
                            'BhavyaUSBIP',
                            style: TextStyle(
                              color: Colors.white,
                              fontSize: 22,
                              fontWeight: FontWeight.bold,
                            ),
                          ),
                        ],
                      ),
                      const SizedBox(height: 14),
                      Text(
                        active
                            ? state['internet'] == true
                                  ? state['tunnel']
                                  : "Listening on ${state['ip']}:3240"
                            : 'Android USB server',
                        style: const TextStyle(
                          color: Color(0xff66e0c6),
                          fontWeight: FontWeight.w600,
                        ),
                      ),
                      if (signedIn)
                        Text(
                          active
                              ? "${state['pc']['name']}  ·  ${state['pc']['ip']}"
                              : state['email'],
                          style: const TextStyle(color: Colors.white70),
                        ),
                    ],
                  ),
                ),
                if (busy || state.isEmpty) const LinearProgressIndicator(),
                if (notice.isNotEmpty)
                  Padding(
                    padding: const EdgeInsets.only(top: 16),
                    child: Text(
                      notice,
                      style: const TextStyle(color: Color(0xffa63712)),
                    ),
                  ),
                if (state.isNotEmpty)
                  ...active
                      ? devices()
                      : signedIn
                      ? setup()
                      : login(),
              ],
            ),
          ),
        ),
      ),
    );
  }
}
