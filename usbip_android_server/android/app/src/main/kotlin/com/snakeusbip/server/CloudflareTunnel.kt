package com.snakeusbip.server

import android.content.Context
import java.io.File
import java.net.InetAddress
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/** Outbound Quick Tunnel. Only the private loopback USB/IP listener is reachable. */
class CloudflareTunnel(context: Context, private val port: Int) {
    private val executable = File(context.applicationInfo.nativeLibraryDir, "libcloudflared.so")
    private val home = context.cacheDir
    private val timer = Executors.newSingleThreadScheduledExecutor()
    private val host = Regex("""https://([a-z0-9-]+)\.trycloudflare\.com\b""")
    private var process: Process? = null
    private var stopped = false
    private var registration = 0
    private var resolving = false
    private var retry = 3L
    private var nextProtocol = "http2"
    @Volatile var address = ""
        private set
    @Volatile var status = "Starting Cloudflare…"
        private set

    fun start() {
        check(executable.canExecute())
        timer.execute { launch() }
    }

    @Synchronized private fun launch() {
        if (stopped) return
        status = "Connecting to Cloudflare…"
        val protocol = nextProtocol
        nextProtocol = if (protocol == "http2") "auto" else "http2"
        val child = try {
            ProcessBuilder(executable.absolutePath, "tunnel", "--no-autoupdate",
                "--protocol", protocol, "--metrics", "127.0.0.1:0",
                "--url", "tcp://127.0.0.1:$port")
                .directory(home).redirectErrorStream(true).apply {
                    environment()["HOME"] = home.absolutePath
                    environment()["TMPDIR"] = home.absolutePath
                }.start()
        } catch (_: Exception) {
            scheduleRetry("Could not start cloudflared")
            return
        }
        process = child
        timer.schedule({ checkRegistration(child) }, 40, TimeUnit.SECONDS)
        Thread({ monitor(child) }, "cloudflare-output").start()
    }

    @Synchronized private fun checkRegistration(child: Process) {
        if (process === child && !resolving && address.isEmpty()) child.destroy()
    }

    // Registration can precede publication of the random DNS record.
    private fun verifyHost(child: Process, url: String, generation: Int, attempt: Int = 0) {
        val resolved = runCatching {
            InetAddress.getAllByName(url.removePrefix("https://")).any {
                !it.isLoopbackAddress && !it.isAnyLocalAddress && !it.isSiteLocalAddress
            }
        }.getOrDefault(false)
        synchronized(this) {
            if (process !== child || registration != generation) return
            if (resolved) {
                resolving = false
                address = url
                status = "Cloudflare connected"
                retry = 3
            } else if (attempt >= 9) {
                resolving = false
                status = "Cloudflare DNS unavailable. Requesting another tunnel…"
                child.destroy()
            } else {
                // Allow propagation, but abandon an unprovisioned Quick Tunnel in
                // about a minute. A new hostname avoids Android's cached NXDOMAIN.
                val delay = if (attempt < 4) 3L else 10L
                status = "Waiting for Cloudflare DNS (${attempt + 1}/9)…"
                timer.schedule({ verifyHost(child, url, generation, attempt + 1) }, delay, TimeUnit.SECONDS)
            }
        }
    }

    private fun monitor(child: Process) {
        var candidate = ""
        var registered = false
        var reason = "Cloudflare disconnected"
        try {
            child.inputStream.bufferedReader().useLines { lines ->
                for (line in lines) {
                    val match = host.find(line)
                    if (match != null && match.groupValues[1] != "api") candidate = match.value
                    if ("Registered tunnel connection" in line) registered = true
                    if ("no such host" in line) reason = "DNS unavailable"
                    if ("certificate" in line && "x509" in line) reason = "TLS verification failed"
                    synchronized(this) {
                        if (process !== child) return
                        if ("Retrying connection" in line || "Connection terminated" in line) {
                            registered = false
                            registration++
                            resolving = false
                            address = ""
                            status = "Reconnecting to Cloudflare…"
                            timer.schedule({ checkRegistration(child) }, 35, TimeUnit.SECONDS)
                        }
                        if (registered && candidate.isNotEmpty() && address.isEmpty() && !resolving) {
                            resolving = true
                            val generation = ++registration
                            val url = candidate
                            timer.execute { verifyHost(child, url, generation) }
                        }
                    }
                }
            }
        } catch (_: Exception) {
            // Closing the service also closes the child's output pipe.
        } finally {
            child.destroy()
            synchronized(this) {
                if (process === child) {
                    process = null
                    resolving = false
                    address = ""
                    scheduleRetry(reason)
                }
            }
        }
    }

    private fun scheduleRetry(reason: String) {
        if (stopped) return
        status = "$reason. Retrying in $retry s…"
        timer.schedule({ launch() }, retry, TimeUnit.SECONDS)
        retry = (retry * 2).coerceAtMost(60)
    }

    @Synchronized fun stop() {
        stopped = true
        timer.shutdownNow()
        process?.destroy()
        process = null
        address = ""
    }
}
