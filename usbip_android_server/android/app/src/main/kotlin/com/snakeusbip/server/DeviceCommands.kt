package com.snakeusbip.server

import org.json.JSONObject

object DeviceCommands {
    fun apply(record: JSONObject, client: String, now: Long, setPaused: (Boolean) -> Unit) {
        val cmd = record.optString("command", "none")
        if (record.optString("command_status") == "pending") {
            val target = record.optString("target_client_id")
            val ok = when (cmd) {
                // Older dashboard builds send only command and command_status.
                "connect" -> (target.isEmpty() || target == client) &&
                    (!record.has("command_issued_at_ms") || now -
                        record.optLong("command_issued_at_ms") in -60000L..60000L)
                "disconnect" -> target.isEmpty() || target == client
                "enable_on_server", "disable_on_server" -> true
                else -> false
            }
            if (ok) {
                setPaused(cmd == "disconnect" || cmd == "enable_on_server")
                record.put("target_client_id", client)
                if (cmd == "connect" && !record.has("command_issued_at_ms")) {
                    record.put("command_issued_at_ms", JSONObject().put(".sv", "timestamp"))
                }
            }
            record.put("command_status", if (ok) "done" else "error")
            if (!ok || cmd.endsWith("_on_server")) record.put("command", "none")
        }
    }
}
