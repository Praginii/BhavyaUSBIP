import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:usbip_android_server/main.dart';

void main() {
  testWidgets('Sharing requires a selected PC and an explicit USB action', (
    tester,
  ) async {
    tester.view.physicalSize = const Size(440, 1050);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);
    const channel = MethodChannel('bhavya/usb');
    final calls = <MethodCall>[];
    final state = <String, dynamic>{
      'name': 'Phone',
      'email': '',
      'active': false,
      'starting': false,
      'ips': ['192.168.1.2'],
      'pcs': [
        {'id': 'desk', 'ip': '192.168.1.3', 'name': 'Office PC'},
      ],
      'devices': [
        {
          'id': 1002,
          'name': 'Scanner',
          'bus': '1-2',
          'vid': '1000:2000',
          'state': 'private',
        },
      ],
    };
    final messenger = tester.binding.defaultBinaryMessenger;
    messenger.setMockMethodCallHandler(channel, (call) async {
      if (call.method == 'snapshot') return state;
      calls.add(call);
      if (call.method == 'login') state['email'] = 'test@example.org';
      if (call.method == 'start') {
        state['active'] = true;
        state['pc'] = state['pcs'].first;
        state['ip'] = state['ips'].first;
      }
      if (call.method == 'share') state['devices'].first['state'] = 'shared';
      return null;
    });
    addTearDown(() => messenger.setMockMethodCallHandler(channel, null));
    await tester.pumpWidget(const ServerApp());
    await tester.pumpAndSettle();
    Future<void> tap(String label) async {
      await tester.ensureVisible(find.text(label));
      await tester.tap(find.text(label));
      await tester.pumpAndSettle();
    }

    await tap('Sign in');
    expect(
      tester
          .widget<FilledButton>(
            find.widgetWithText(FilledButton, 'Start server'),
          )
          .onPressed,
      isNull,
    );
    await tap('Internet via Cloudflare');
    expect(find.text('Android network address'), findsNothing);
    await tap('Office PC');
    await tap('Start server');
    expect(calls.last.arguments['id'], 'desk');
    expect(calls.last.arguments['internet'], isTrue);
    expect(find.text('Private'), findsOneWidget);
    await tap('Share');
    expect(calls.last.arguments['id'], 1002);
    expect(find.text('Ready'), findsOneWidget);
    await tap('Stop sharing');
    expect(calls.last.method, 'revoke');
    await tester.pumpWidget(const SizedBox());
  });
}
