package com.snakeusbip.server

import android.os.SystemClock
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.io.IOException

class AccessDenied : IOException()

/** Firebase client credentials stay in process memory, including during foreground service use. */
class Firebase(
    private val authBase: String = "https://identitytoolkit.googleapis.com",
    private val root: String = "https://usbip-c0060-default-rtdb.firebaseio.com",
    private val refreshBase: String = "https://securetoken.googleapis.com",
    private val namespace: String = ""
) {
    private val apiKey = "AIzaSyBEuwGCKBnaqOs-7z28YFddhvzb4-0elDE"
    private var token = ""
    private var refresh = ""
    private var uid = ""
    private var expires = 0L
    private var serverTime = 0L
    private var sampledAt = 0L

    fun now(): Long = if (serverTime == 0L) System.currentTimeMillis()
        else serverTime + (SystemClock.elapsedRealtime() - sampledAt)

    private fun sample(time: Long) {
        if (time <= 0) return
        sampledAt = SystemClock.elapsedRealtime()
        serverTime = time
    }


    data class Snapshot(val value: JSONObject, val etag: String?)

    private fun request(url: String, data: JSONObject? = null, method: String = "GET",
                        etag: String? = null, conditional: Boolean = false, form: String? = null): Snapshot {
        val http = URL(url).openConnection() as HttpURLConnection
        try {
            http.connectTimeout = 6000
            http.readTimeout = 7000
            http.instanceFollowRedirects = false
            http.requestMethod = method
            http.useCaches = false
            if (conditional) http.setRequestProperty("X-Firebase-ETag", "true")
            if (etag != null) http.setRequestProperty("If-Match", etag)
            if (data != null || form != null) {
                http.doOutput = true
                http.setRequestProperty("Content-Type", if (form != null) "application/x-www-form-urlencoded" else "application/json")
                http.outputStream.use { it.write((form ?: data.toString()).toByteArray()) }
            }
            when (http.responseCode) {
                400, 401, 403 -> throw AccessDenied()
                412 -> throw ConcurrentModificationException()
                in 200..299 -> Unit
                else -> throw IOException("Firebase unavailable")
            }
            if (url.startsWith(root + "/")) sample(http.date)
            val body = http.inputStream.bufferedReader().use { it.readText() }
            if (body.trim() == "true") throw AccessDenied()
            return Snapshot(if (body.trimStart().startsWith("{")) JSONObject(body) else JSONObject(),
                http.getHeaderField("ETag"))
        } finally {
            http.disconnect()
        }
    }

    fun login(email: String, password: String) {
        val auth = request("$authBase/v1/accounts:signInWithPassword?key=$apiKey",
            JSONObject().put("email", email).put("password", password).put("returnSecureToken", true), "POST").value
        token = auth.getString("idToken")
        uid = auth.getString("localId")
        refresh = auth.getString("refreshToken")
        expires = SystemClock.elapsedRealtime() + 3300000L
        read("disabled")
    }

    private fun url(path: String): String {
        if (SystemClock.elapsedRealtime() >= expires) {
            val auth = request("$refreshBase/v1/token?key=$apiKey",
                method = "POST", form = "grant_type=refresh_token&refresh_token=" + URLEncoder.encode(refresh, "UTF-8")).value
            token = auth.getString("id_token")
            refresh = auth.getString("refresh_token")
            expires = SystemClock.elapsedRealtime() + 3300000L
        }
        return "$root/users/$uid/$path.json?auth=" + URLEncoder.encode(token, "UTF-8") + namespace
    }

    fun read(path: String, conditional: Boolean = false) = request(url(path), conditional = conditional)
    fun write(path: String, obj: JSONObject, etag: String? = null) {
        val result = request(url(path), obj, "PUT", etag)
        // The local RTDB emulator omits Date. The acknowledged server timestamp
        // also works when the Android wall clock is inaccurate.
        if (obj.optJSONObject("last_seen_ms")?.optString(".sv") == "timestamp") {
            sample(result.value.optLong("last_seen_ms"))
        }
    }
}
