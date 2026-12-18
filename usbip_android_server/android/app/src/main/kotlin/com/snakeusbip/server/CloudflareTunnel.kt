package com.snakeusbip.server

import android.content.Context
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.DataInputStream
import java.io.File
import java.io.IOException
import java.io.OutputStream
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket
import java.nio.ByteBuffer
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit
import java.util.zip.InflaterInputStream

/**
 * Outbound reverse-relay client that connects through the selected Windows PC's
 * active BhavyaWire server (direct LAN :3245 when reachable, otherwise via the PC's
 * existing Cloudflare tunnel via `libcloudflared.so access tcp`).
 */
class CloudflareTunnel(
    context: Context,
    private val usbipPort: Int,
    private val peerId: String,
    private val secret: String,
    private val pcIp: String,
    private val pcTunnelHost: String,
    private val pcRelayPort: Int = 3245,
) {
    constructor(context: Context, usbipPort: Int) : this(
        context, usbipPort, "", "", "", "", 3245,
    )
    private val executable = File(context.applicationInfo.nativeLibraryDir, "libcloudflared.so")
    private val home = context.cacheDir
    private val timer = Executors.newSingleThreadScheduledExecutor()
    private val channels = ConcurrentHashMap<Int, Socket>()
    private val sendLock = Any()

    @Volatile private var stopped = false
    @Volatile private var cfProcess: Process? = null
    @Volatile private var relaySocket: Socket? = null
    @Volatile private var relayOut: OutputStream? = null
    @Volatile private var hbTask: ScheduledFuture<*>? = null
    private var retryDelaySec = 3L

    @Volatile var connected = false
        private set
    @Volatile var address = ""
        private set
    @Volatile var status = "Connecting to PC tunnel…"
        private set

    fun start() {
        timer.execute { connectLoop() }
    }

    private fun connectLoop() {
        if (stopped) return
        try {
            val (sock, viaLan) = openTransportSocket()
            if (stopped) {
                runCatching { sock.close() }
                return
            }
            relaySocket = sock
            sock.tcpNoDelay = true
            sock.soTimeout = 45000
            val out = sock.getOutputStream()
            val inp = DataInputStream(sock.getInputStream())
            relayOut = out

            val regPayload = JSONObject()
                .put("peer_id", peerId)
                .put("secret", secret)
                .toString()
                .toByteArray(Charsets.UTF_8)
            sendFrame(out, BW_REV_REGISTER, regPayload)

            val (ackType, ackPayload) = readFrame(inp)
                ?: throw IOException("PC server closed connection during handshake")
            if (ackType != BW_REV_REG_ACK) {
                throw IOException("Unexpected handshake response: $ackType")
            }
            val ack = JSONObject(String(ackPayload, Charsets.UTF_8))
            if (!ack.optBoolean("ok")) {
                throw IOException("Registration rejected: ${ack.optString("error", "unknown")}")
            }

            retryDelaySec = 3L
            connected = true
            address = if (pcTunnelHost.isNotEmpty()) "https://$pcTunnelHost" else "lan://$pcIp"
            status = if (viaLan) "Connected via PC LAN relay" else "Connected via PC tunnel"

            hbTask?.cancel(false)
            hbTask = timer.scheduleAtFixedRate(
                { sendHeartbeat() },
                10L, 10L, TimeUnit.SECONDS,
            )

            pumpFrames(inp, out)
            if (!stopped) throw IOException("PC tunnel disconnected")
        } catch (e: Exception) {
            cleanupAttempt()
            if (!stopped) {
                val reason = e.message?.take(60)?.ifBlank { "Tunnel connection lost" } ?: "Tunnel connection lost"
                scheduleRetry(reason)
            }
        }
    }

    private fun openTransportSocket(): Pair<Socket, Boolean> {
        if (pcIp.isNotEmpty()) {
            val direct = tryDirectTcp(pcIp, pcRelayPort, 1200)
            if (direct != null) return direct to true
        }
        val cleanHost = pcTunnelHost.removePrefix("https://").removePrefix("http://").trimEnd('/')
        if (cleanHost.isEmpty()) {
            throw IOException("PC has no active Cloudflare tunnel (enable BhavyaWire on PC)")
        }
        if (!executable.canExecute()) {
            throw IOException("libcloudflared.so missing in APK")
        }
        status = "Opening PC tunnel ($cleanHost)…"
        val cfPort = freeLocalPort()
        val child = ProcessBuilder(
            executable.absolutePath,
            "access", "tcp",
            "--hostname", cleanHost,
            "--url", "127.0.0.1:$cfPort",
        ).directory(home).redirectErrorStream(true).apply {
            environment()["HOME"] = home.absolutePath
            environment()["TMPDIR"] = home.absolutePath
        }.start()
        cfProcess = child

        // Drain cloudflared output asynchronously so its pipe never stalls.
        Thread({
            runCatching { child.inputStream.bufferedReader().forEachLine { } }
        }, "cloudflared-access-log").apply { isDaemon = true }.start()

        val deadline = System.currentTimeMillis() + 15000L
        while (!stopped && System.currentTimeMillis() < deadline) {
            if (runCatching { child.exitValue() }.isSuccess) {
                throw IOException("cloudflared access exited early")
            }
            val s = tryDirectTcp("127.0.0.1", cfPort, 1000)
            if (s != null) return s to false
            Thread.sleep(250)
        }
        throw IOException("Timed out connecting to PC tunnel")
    }

    private fun tryDirectTcp(host: String, port: Int, timeoutMs: Int): Socket? {
        return try {
            Socket().apply {
                connect(InetSocketAddress(host, port), timeoutMs)
            }
        } catch (_: Exception) {
            null
        }
    }

    private fun freeLocalPort(): Int = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1")).use {
        it.localPort
    }

    private fun pumpFrames(inp: DataInputStream, out: OutputStream) {
        while (!stopped) {
            val frame = readFrame(inp) ?: break
            val (msgType, payload) = frame
            when (msgType) {
                BW_PONG -> Unit
                BW_REV_OPEN -> {
                    if (payload.size >= 4) {
                        val chanId = ByteBuffer.wrap(payload, 0, 4).int
                        openLocalChannel(chanId, out)
                    }
                }
                BW_REV_DATA -> {
                    if (payload.size > 4) {
                        val chanId = ByteBuffer.wrap(payload, 0, 4).int
                        val localSock = channels[chanId]
                        if (localSock != null) {
                            try {
                                localSock.getOutputStream().write(payload, 4, payload.size - 4)
                                localSock.getOutputStream().flush()
                            } catch (_: Exception) {
                                closeLocalChannel(chanId, notify = true)
                            }
                        }
                    }
                }
                BW_REV_CLOSE -> {
                    if (payload.size >= 4) {
                        val chanId = ByteBuffer.wrap(payload, 0, 4).int
                        closeLocalChannel(chanId, notify = false)
                    }
                }
            }
        }
    }

    private fun openLocalChannel(chanId: Int, out: OutputStream) {
        val localSock = try {
            Socket("127.0.0.1", usbipPort).apply { tcpNoDelay = true }
        } catch (_: Exception) {
            closeLocalChannel(chanId, notify = true)
            return
        }
        channels[chanId] = localSock
        Thread({
            val buf = ByteArray(32768)
            val chanHdr = ByteBuffer.allocate(4).putInt(chanId).array()
            try {
                val localIn = localSock.getInputStream()
                while (!stopped && !localSock.isClosed) {
                    val n = localIn.read(buf)
                    if (n <= 0) break
                    val pkt = ByteArray(4 + n)
                    System.arraycopy(chanHdr, 0, pkt, 0, 4)
                    System.arraycopy(buf, 0, pkt, 4, n)
                    sendFrame(out, BW_REV_DATA, pkt)
                }
            } catch (_: Exception) {
                // Socket closed or EOF.
            } finally {
                closeLocalChannel(chanId, notify = true)
            }
        }, "bw-rev-ch-$chanId").apply { isDaemon = true }.start()
    }

    private fun closeLocalChannel(chanId: Int, notify: Boolean) {
        val removed = channels.remove(chanId)
        if (removed != null) {
            runCatching { removed.close() }
        }
        val out = relayOut
        if (notify && !stopped && out != null) {
            val payload = ByteBuffer.allocate(4).putInt(chanId).array()
            runCatching { sendFrame(out, BW_REV_CLOSE, payload) }
        }
    }

    private fun sendHeartbeat() {
        val out = relayOut ?: return
        try {
            sendFrame(out, BW_PING, HEARTBEAT_BYTES)
        } catch (_: Exception) {
            runCatching { relaySocket?.close() }
        }
    }

    private fun sendFrame(out: OutputStream, msgType: Int, payload: ByteArray) {
        val hdr = ByteBuffer.allocate(8)
            .put('B'.code.toByte())
            .put('W'.code.toByte())
            .put(msgType.toByte())
            .put(0.toByte())
            .putInt(payload.size)
            .array()
        synchronized(sendLock) {
            out.write(hdr)
            if (payload.isNotEmpty()) out.write(payload)
            out.flush()
        }
    }

    private fun readFrame(inp: DataInputStream): Pair<Int, ByteArray>? {
        return try {
            val b0 = inp.readByte().toInt() and 0xFF
            val b1 = inp.readByte().toInt() and 0xFF
            if (b0 != 'B'.code || b1 != 'W'.code) return null
            val msgType = inp.readUnsignedByte()
            val flags = inp.readUnsignedByte()
            val length = inp.readInt()
            if (length < 0 || length > 64 * 1024 * 1024) return null
            val raw = ByteArray(length)
            inp.readFully(raw)
            val data = if ((flags and BW_FLAG_ZLIB) != 0) inflate(raw) else raw
            msgType to data
        } catch (_: Exception) {
            null
        }
    }

    private fun inflate(compressed: ByteArray): ByteArray {
        val out = ByteArrayOutputStream()
        InflaterInputStream(compressed.inputStream()).use { inf ->
            inf.copyTo(out)
        }
        return out.toByteArray()
    }

    private fun scheduleRetry(reason: String) {
        if (stopped) return
        connected = false
        address = ""
        status = "$reason. Retrying in ${retryDelaySec}s…"
        timer.schedule({ connectLoop() }, retryDelaySec, TimeUnit.SECONDS)
        retryDelaySec = (retryDelaySec * 2).coerceAtMost(15L)
    }

    private fun cleanupAttempt() {
        connected = false
        address = ""
        hbTask?.cancel(false)
        hbTask = null
        relayOut = null
        val sock = relaySocket
        relaySocket = null
        if (sock != null) runCatching { sock.close() }
        for (id in channels.keys.toList()) {
            channels.remove(id)?.let { runCatching { it.close() } }
        }
        val child = cfProcess
        cfProcess = null
        if (child != null) runCatching { child.destroy() }
    }

    fun stop() {
        stopped = true
        cleanupAttempt()
        timer.shutdownNow()
    }

    companion object {
        private const val BW_FLAG_ZLIB = 0x01
        private const val BW_PING = 0x09
        private const val BW_PONG = 0x0A
        private const val BW_REV_REGISTER = 0x0C
        private const val BW_REV_REG_ACK = 0x0D
        private const val BW_REV_OPEN = 0x10
        private const val BW_REV_DATA = 0x11
        private const val BW_REV_CLOSE = 0x12
        private val HEARTBEAT_BYTES = "hb".toByteArray(Charsets.UTF_8)
    }
}
