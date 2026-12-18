package com.snakeusbip.server

import android.Manifest
import android.os.Build
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel

class MainActivity : FlutterActivity() {
    override fun configureFlutterEngine(engine: FlutterEngine) {
        super.configureFlutterEngine(engine)
        MethodChannel(engine.dartExecutor.binaryMessenger, "bhavya/usb").setMethodCallHandler { call, result ->
            fun field(key: String) = call.argument<String>(key).orEmpty()
            if (call.method in listOf("login", "refresh")) {
                Hub.worker.execute {
                    try {
                        if (call.method == "login") Hub.login(field("email"), field("password"))
                        else Hub.refresh()
                        runOnUiThread { result.success(null) }
                    } catch (e: Exception) {
                        val reason = if (e is AccessDenied) "Check your email, password and account access."
                            else "Cannot reach Firebase. Check your connection."
                        runOnUiThread { result.error("firebase", reason, null) }
                    }
                }
                return@setMethodCallHandler
            }
            try {
                when (call.method) {
                    "snapshot" -> return@setMethodCallHandler result.success(Hub.snapshot(this))
                    "logout" -> Hub.logout()
                    "start" -> {
                        Hub.prepare(this, field("id"), field("ip"), field("name"), call.argument<Boolean>("internet") == true)
                        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != 0)
                            requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), 10)
                    }
                    "stop" -> Hub.service?.stopSelf()
                    "share", "revoke" -> {
                        val server = checkNotNull(Hub.service)
                        val device = Hub.devices(this).first { it.deviceId == call.argument<Int>("id") }
                        Hub.message = ""
                        if (call.method == "share") server.share(device) else server.revoke(device.deviceId)
                    }
                    else -> return@setMethodCallHandler result.notImplemented()
                }
                result.success(null)
            } catch (_: Exception) {
                result.error("usb", "Check the device, selected PC and network address, then retry.", null)
            }
        }
    }
}
