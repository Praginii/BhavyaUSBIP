package com.snakeusbip.server

import android.content.Context
import android.content.Intent
import android.hardware.usb.UsbManager
import android.os.Build
import android.os.SystemClock
import androidx.core.content.ContextCompat
import org.cgutman.usbip.server.UsbIpServer
import org.cgutman.usbip.service.UsbIpService
import org.json.JSONObject
import java.net.Inet4Address
import java.net.InetAddress
import java.net.NetworkInterface
import java.util.UUID
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/** One foreground server per process. All cloud operations run on the same worker. */
object Hub {
    val worker = Executors.newSingleThreadScheduledExecutor()
    @Volatile var message = ""
    @Volatile var service: UsbIpService? = null
    @Volatile var starting = false
    @Volatile private var db: Firebase? = null
    @Volatile private var email = ""
    @Volatile private var pcs = listOf<Map<String, String>>()
    private var peer = emptyMap<String, String>()
    @Volatile private var internet = false
    @Volatile private var tunnel: CloudflareTunnel? = null
    private var local = ""
    private var path = ""
    private var peerKey = ""
    private var relaySecret = ""
    private var name = ""
    private var registered = false
    private var nextPeerCheck = 0L
    private var lastSuccess = 0L

    private fun privateIp(address: InetAddress): Boolean {
        val bytes = address.address
        return address is Inet4Address && (address.isSiteLocalAddress ||
            (bytes[0].toInt() == 100 && (bytes[1].toInt() and 255) in 64..127))
    }

    fun addresses(): List<String> = NetworkInterface.getNetworkInterfaces()?.toList().orEmpty()
        .filter { it.isUp && !it.isLoopback }
        .flatMap { it.inetAddresses.toList() }.filterIsInstance<Inet4Address>()
        .filter { privateIp(it) }
        .mapNotNull { it.hostAddress }.distinct()

    private fun computers(cloud: Firebase): List<Map<String, String>> {
        val computers = cloud.read("computers").value
        return computers.keys().asSequence().mapNotNull { id ->
            val pc = computers.optJSONObject(id) ?: return@mapNotNull null
            val ip = pc.optString("local_ip")
            if (!pc.optBoolean("online") || pc.optString("os").startsWith("Android") ||
                !ip.matches(Regex("""\d{1,3}(\.\d{1,3}){3}""")) ||
                cloud.now() - pc.optLong("last_seen_ms") > 60000) return@mapNotNull null
            val address = runCatching { InetAddress.getByName(ip) }.getOrNull() ?: return@mapNotNull null
            if (!privateIp(address) || address.hostAddress != ip) return@mapNotNull null
            val tun = pc.optString("tunnel_address")
                .removePrefix("https://").removePrefix("http://").trimEnd('/')
            val engine = pc.optString("engine", "usbip")
            mapOf("id" to id, "name" to pc.optString("name", id), "ip" to ip,
                "tunnel" to tun, "engine" to engine)
        }.toList()
    }

    fun login(user: String, password: String) {
        check(service == null && !starting)
        val cloud = Firebase()
        cloud.login(user, password)
        pcs = computers(cloud)
        db = cloud
        email = user
        message = ""
    }

    fun refresh() { pcs = computers(checkNotNull(db)) }

    fun logout() {
        check(service == null && !starting)
        db = null
        pcs = emptyList()
        email = ""
        message = ""
    }

    fun prepare(context: Context, id: String, ip: String, label: String, remote: Boolean) {
        check(service == null && !starting && db != null)
        peer = pcs.first { it["id"] == id }
        require(remote || (ip in addresses() && ip != peer["ip"]))
        if (remote) {
            require(peer["engine"] == "bhavyawire") {
                "Switch the selected Windows PC Server to BhavyaWire engine."
            }
        }
        internet = remote
        // Never let the Windows LAN probe select an unrelated host on a remote subnet.
        local = if (remote) "" else ip
        name = label.trim().take(50).ifBlank { Build.MODEL }
        val prefs = context.getSharedPreferences("server", Context.MODE_PRIVATE)
        val key = prefs.getString("id", null) ?: "android_" + UUID.randomUUID().toString()
        prefs.edit().putString("id", key).putString("name", name).apply()
        peerKey = key
        relaySecret = if (remote) UUID.randomUUID().toString() else ""
        path = "computers/$key"
        message = ""
        starting = true
        try {
            ContextCompat.startForegroundService(context, Intent(context, UsbIpService::class.java))
        } catch (e: Exception) {
            starting = false
            throw e
        }
    }

    fun start(s: UsbIpService, server: UsbIpServer): Boolean {
        if (!starting || db == null) return false
        return try {
            if (internet) {
                val port = server.startTunnel(s, s.tunnelAccess)
                tunnel = CloudflareTunnel(
                    s,
                    port,
                    peerId = peerKey,
                    secret = relaySecret,
                    pcIp = peer["ip"].orEmpty(),
                    pcTunnelHost = peer["tunnel"].orEmpty(),
                    pcRelayPort = 3245,
                ).also { it.start() }
            } else {
                server.start(s, InetAddress.getByName(local), InetAddress.getByName(peer.getValue("ip")))
            }
            service = s
            registered = false
            nextPeerCheck = 0L
            lastSuccess = SystemClock.elapsedRealtime()
            worker.execute { sync(s) }
            true
        } catch (_: Exception) {
            message = if (internet) "Cloudflare connector unavailable. Check the APK or use LAN."
                else "Could not listen on $local:3240. Check the network and retry."
            false
        } finally {
            starting = false
        }
    }

    private fun computer(running: Boolean): JSONObject {
        val tun = if (running) tunnel else null
        val url = tun?.address.orEmpty()
        val ready = running && (!internet || tun?.connected == true)
        val exposedIp = if (internet) peer["ip"].orEmpty() else local
        return JSONObject()
        .put("name", name).put("online", ready).put("local_ip", exposedIp)
        .put("hostname", Build.MODEL).put("os", "Android " + Build.VERSION.RELEASE)
        .put("version", "1.1.3").put("engine", if (internet) "android_relay" else "usbip")
        .put("relay_pc_id", if (internet && ready) peer.getValue("id") else "")
        .put("relay_peer_id", if (internet && ready) peerKey else "")
        .put("relay_token", if (internet && ready) relaySecret else "")
        .put("relay_port", 3245)
        .put("tunnel_online", internet && ready && url.startsWith("https://"))
        .put("tunnel_address", if (url.startsWith("https://")) url else "")
        .put("last_seen", System.currentTimeMillis() / 1000)
        .put("last_seen_ms", JSONObject().put(".sv", "timestamp"))
    }

    fun closed(s: UsbIpService) {
        if (service !== s) return
        val cloud = db
        val destination = path
        tunnel?.stop()
        tunnel = null
        val offline = computer(false)
        service = null
        worker.execute { if (registered) runCatching { cloud?.write(destination, offline) } }
    }

    fun devices(context: Context) =
        (context.getSystemService(Context.USB_SERVICE) as UsbManager).deviceList.values

    fun snapshot(context: Context): Map<String, Any> {
        val server = service
        val devices = devices(context).map { d ->
            mapOf("id" to d.deviceId, "name" to (d.productName ?: "USB device"),
                "bus" to UsbIpService.bus(d), "vid" to "%04X:%04X".format(d.vendorId, d.productId),
                "state" to (server?.state(d) ?: "private"))
        }
        return mapOf("internet" to internet, "tunnel" to tunnel?.status.orEmpty(),
            "email" to email, "pcs" to pcs, "ips" to addresses(),
            "active" to (server != null), "starting" to starting, "message" to message,
            "ip" to local, "pc" to peer, "devices" to devices,
            "name" to (context.getSharedPreferences("server", 0).getString("name", Build.MODEL) ?: Build.MODEL))
    }

    private fun sync(s: UsbIpService) {
        if (service !== s) return
        val cloud = db ?: return
        try {
            if (!s.listening() || (!internet && local !in addresses())) {
                message = "Network changed. Start again on the current address."
                s.stopSelf()
                return
            }
            if (SystemClock.elapsedRealtime() >= nextPeerCheck) {
                val pc = cloud.read("computers/${peer.getValue("id")}").value
                val latestTun = pc.optString("tunnel_address")
                    .removePrefix("https://").removePrefix("http://").trimEnd('/')
                val oldTun = peer["tunnel"].orEmpty()
                if (!pc.optBoolean("online") || (!internet && pc.optString("local_ip") != peer["ip"]) ||
                    (internet && pc.optString("engine") != "bhavyawire") ||
                    (internet && oldTun.isNotEmpty() && latestTun.isNotEmpty() && latestTun != oldTun) ||
                    cloud.now() - pc.optLong("last_seen_ms") > 60000) {
                    message = if (internet) "Windows PC tunnel restarted or offline. Refresh and start again."
                        else "Windows PC offline or address changed. Refresh the PC list."
                    s.stopSelf()
                    return
                }
                nextPeerCheck = SystemClock.elapsedRealtime() + 15000
            }
            val old = if (registered) cloud.read(path, true) else null
            if (old != null && !old.value.has("name")) {
                registered = false
                message = "Server removed from dashboard."
                s.stopSelf()
                return
            }
            val records = JSONObject()
            for (d in devices(s)) {
                if (s.state(d) in listOf("private", "pending")) continue
                val bus = s.exportId(d, internet) ?: continue
                val key = UsbIpService.bus(d).replace('-', '_')
                val record = old?.value?.optJSONObject("usb_devices")?.optJSONObject(key)
                    ?.takeIf { it.optString("bus_id") == bus } ?: JSONObject()
                val client = peer.getValue("id")
                DeviceCommands.apply(record, client, cloud.now()) { pause -> s.setPaused(d.deviceId, pause) }
                val state = s.state(d)
                if (state == "private") continue
                if (record.optString("command") == "none") record.remove("command_issued_at_ms")
                if (record.optString("command") == "connect" && state != "in_use" &&
                    cloud.now() - record.optLong("command_issued_at_ms") > 60000) {
                    record.put("command", "none").put("command_status", "error")
                }
                record.put("name", d.productName ?: "USB device").put("bus_id", bus)
                    .put("display_bus_id", UsbIpService.bus(d))
                    .put("vid_pid", "%04X:%04X".format(d.vendorId, d.productId))
                    .put("status", state).put("allowed_client_id", client)
                    .put("allowed_client_name", peer["name"])
                    .put("attached_client_id", if (state == "in_use") client else "")
                records.put(key, record)
            }
            if (service !== s) return
            val tag = if (old != null) checkNotNull(old.etag) else null
            cloud.write(path, computer(true).put("usb_devices", records), tag)
            registered = true
            lastSuccess = SystemClock.elapsedRealtime()
            if (message.startsWith("Sync")) message = ""
        } catch (_: AccessDenied) {
            message = "Account access denied. Sign in again."
            db = null
            email = ""
            pcs = emptyList()
            s.stopSelf()
            return
        } catch (_: ConcurrentModificationException) {
            // A client wrote a newer command between read and write. Read it on the next tick.
        } catch (_: Exception) {
            message = "Sync interrupted. Retrying…"
        }
        if (SystemClock.elapsedRealtime() - lastSuccess > 60000) {
            message = "Firebase unavailable. Sharing stopped."
            s.stopSelf()
            return
        }
        val delaySec = if (internet && tunnel?.connected != true) 1L else 3L
        worker.schedule({ sync(s) }, delaySec, TimeUnit.SECONDS)
    }
}
