package io.github.homebound.net

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import io.github.homebound.data.Settings
import org.json.JSONObject
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.Inet4Address
import java.net.InetAddress
import java.net.SocketTimeoutException

data class Endpoint(val host: String, val port: Int)

object Discovery {

    /** The Wi-Fi network, if the phone is on one (also when it has no internet access). */
    @Suppress("DEPRECATION")
    fun wifiNetwork(ctx: Context): Network? {
        val cm = ctx.getSystemService(ConnectivityManager::class.java)
        val active = cm.activeNetwork
        val caps = active?.let { cm.getNetworkCapabilities(it) }
        if (caps != null && caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)) return active
        // Wi-Fi without internet is often not the "active" network: look at all of them.
        return cm.allNetworks.firstOrNull { n ->
            cm.getNetworkCapabilities(n)?.let {
                it.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) || it.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET)
            } == true
        }
    }

    fun isUnmetered(ctx: Context, network: Network): Boolean {
        val cm = ctx.getSystemService(ConnectivityManager::class.java)
        return cm.getNetworkCapabilities(network)?.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_METERED) == true
    }

    /** Find the paired PC on the current network: last known address first, then a UDP broadcast. */
    fun find(ctx: Context, settings: Settings, network: Network): Endpoint? {
        val candidates = (listOf(settings.lastHost) + settings.pairedHosts).filter { it.isNotBlank() }.distinct()
        for (host in candidates) {
            if (probe(settings, host, settings.port, network)) return Endpoint(host, settings.port)
        }
        for (reply in broadcast(ctx, network, settings.serverId, settings.discoveryPort)) {
            if (probe(settings, reply.host, reply.port, network)) {
                settings.lastHost = reply.host
                return reply
            }
        }
        return null
    }

    /** TLS hello with the pinned certificate: only succeeds if this really is our PC. */
    fun probe(settings: Settings, host: String, port: Int, network: Network?): Boolean = runCatching {
        val hello = ServerApi(host, port, settings.fingerprint, null, network).hello()
        settings.serverId.isEmpty() || hello.optString("server_id") == settings.serverId
    }.getOrDefault(false)

    /** Ask "is my PC here?" on the LAN. Returns the addresses that answered. */
    fun broadcast(ctx: Context, network: Network?, serverId: String?, discoveryPort: Int): List<Endpoint> {
        val found = LinkedHashSet<Endpoint>()
        val msg = JSONObject().put("t", "homebound-discover").apply { if (!serverId.isNullOrEmpty()) put("server_id", serverId) }
            .toString().toByteArray()
        runCatching {
            DatagramSocket().use { sock ->
                network?.bindSocket(sock)
                sock.broadcast = true
                sock.soTimeout = 700
                val targets = broadcastAddresses(ctx, network) + InetAddress.getByName("255.255.255.255")
                repeat(3) {
                    for (t in targets.distinct()) runCatching { sock.send(DatagramPacket(msg, msg.size, t, discoveryPort)) }
                    val deadline = System.currentTimeMillis() + 700
                    while (System.currentTimeMillis() < deadline) {
                        val buf = ByteArray(2048)
                        val pkt = DatagramPacket(buf, buf.size)
                        try {
                            sock.receive(pkt)
                        } catch (_: SocketTimeoutException) {
                            break
                        }
                        val reply = runCatching { JSONObject(String(pkt.data, 0, pkt.length)) }.getOrNull() ?: continue
                        if (reply.optString("t") != "homebound-here") continue
                        if (!serverId.isNullOrEmpty() && reply.optString("server_id") != serverId) continue
                        found += Endpoint(pkt.address.hostAddress ?: continue, reply.optInt("port", 47800))
                    }
                    if (found.isNotEmpty()) return found.toList()
                }
            }
        }
        return found.toList()
    }

    private fun broadcastAddresses(ctx: Context, network: Network?): List<InetAddress> {
        val cm = ctx.getSystemService(ConnectivityManager::class.java)
        val lp = (network ?: return emptyList()).let { cm.getLinkProperties(it) } ?: return emptyList()
        return lp.linkAddresses.mapNotNull { la ->
            val a = la.address as? Inet4Address ?: return@mapNotNull null
            val prefix = la.prefixLength
            if (prefix !in 1..30) return@mapNotNull null
            val ip = a.address.fold(0L) { acc, b -> (acc shl 8) or (b.toLong() and 0xff) }
            val mask = (0xffffffffL shl (32 - prefix)) and 0xffffffffL
            val bc = (ip and mask) or (mask.inv() and 0xffffffffL)
            InetAddress.getByAddress(byteArrayOf((bc shr 24).toByte(), (bc shr 16).toByte(), (bc shr 8).toByte(), bc.toByte()))
        }
    }
}
