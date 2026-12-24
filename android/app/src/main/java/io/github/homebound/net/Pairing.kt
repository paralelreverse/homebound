package io.github.homebound.net

import android.annotation.SuppressLint
import android.content.Context
import android.net.Uri
import android.os.Build
import android.provider.Settings as AndroidSettings
import io.github.homebound.data.ActivityLog
import io.github.homebound.data.LocalIndex
import io.github.homebound.data.Settings

/** Contents of the QR code shown by the PC: homebound://pair?v=1&id=..&n=..&h=..&p=..&dp=..&fp=..&t=.. */
data class PairingCode(
    val serverId: String, val serverName: String, val hosts: List<String>, val port: Int,
    val discoveryPort: Int, val fingerprint: String, val token: String,
) {
    companion object {
        fun parse(text: String): PairingCode? = runCatching {
            val uri = Uri.parse(text.trim())
            if (uri.scheme != "homebound" || uri.host != "pair") return null
            val fp = uri.getQueryParameter("fp")!!.lowercase()
            require(fp.matches(Regex("[0-9a-f]{64}")))
            PairingCode(
                serverId = uri.getQueryParameter("id") ?: "",
                serverName = uri.getQueryParameter("n") ?: "PC",
                hosts = (uri.getQueryParameter("h") ?: "").split(',').filter { it.isNotBlank() },
                port = uri.getQueryParameter("p")?.toInt() ?: 47800,
                discoveryPort = uri.getQueryParameter("dp")?.toInt() ?: 47801,
                fingerprint = fp,
                token = uri.getQueryParameter("t")!!,
            )
        }.getOrNull()
    }
}

object Pairing {
    fun deviceName(ctx: Context): String =
        AndroidSettings.Global.getString(ctx.contentResolver, AndroidSettings.Global.DEVICE_NAME)
            ?.takeIf { it.isNotBlank() } ?: "${Build.MANUFACTURER} ${Build.MODEL}"

    /**
     * Lets this PC, and only this one, recognise the phone after the app was reinstalled. Android gives every app
     * its own id; a factory reset changes it.
     */
    @SuppressLint("HardwareIds")
    fun phoneId(ctx: Context, serverId: String): String {
        val id = AndroidSettings.Secure.getString(ctx.contentResolver, AndroidSettings.Secure.ANDROID_ID)
        return if (id.isNullOrBlank() || serverId.isEmpty()) "" else sha256Hex("$id:$serverId".toByteArray())
    }

    /** Blocking; call from a background thread.  Returns null on success, else an error message. */
    fun pair(ctx: Context, code: PairingCode): String? {
        val settings = Settings(ctx)
        val network = Discovery.wifiNetwork(ctx)
        // the addresses in the QR code first, then ask the LAN
        val candidates = code.hosts.map { Endpoint(it, code.port) }.toMutableList()
        var lastError: String? = null
        var triedBroadcast = false
        var i = 0
        while (true) {
            if (i >= candidates.size) {
                if (triedBroadcast) break
                triedBroadcast = true
                candidates += Discovery.broadcast(ctx, network, code.serverId, code.discoveryPort)
                if (i >= candidates.size) break
            }
            val ep = candidates[i++]
            try {
                val api = ServerApi(ep.host, ep.port, code.fingerprint, null, network)
                val r = api.pair(code.token, deviceName(ctx), "${Build.MANUFACTURER} ${Build.MODEL}",
                    "Android ${Build.VERSION.RELEASE}", phoneId(ctx, code.serverId))
                val continued = r.optBoolean("continued")
                if (settings.deviceId != r.getString("device_id")) {
                    LocalIndex.get(ctx).clear() // a different backup: ask the PC about every file
                    settings.compareWithPc = continued
                }
                settings.savePairing(
                    serverId = r.getString("server_id"), serverName = r.optString("server_name", code.serverName),
                    fingerprint = code.fingerprint, deviceId = r.getString("device_id"),
                    deviceKey = r.getString("device_key"), hosts = code.hosts, port = ep.port,
                    discoveryPort = code.discoveryPort, host = ep.host,
                )
                ActivityLog.add(ctx, "Paired with ${settings.serverName}" + if (continued) " again: the earlier backup continues" else "")
                return null
            } catch (e: ApiException) {
                return e.message
            } catch (e: Exception) {
                lastError = e.message
            }
        }
        return "Can't reach ${code.serverName}. Make sure the phone is on the same Wi-Fi as the PC and that the " +
            "PC's firewall allows TCP port ${code.port} and UDP port ${code.discoveryPort}." +
            (lastError?.let { "\n($it)" } ?: "")
    }
}
