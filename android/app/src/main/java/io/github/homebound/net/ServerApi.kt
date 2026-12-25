package io.github.homebound.net

import android.net.Network
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okio.BufferedSink
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.IOException
import java.security.MessageDigest
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLContext
import javax.net.ssl.X509TrustManager

class ApiException(val status: Int, val error: String, message: String, val body: JSONObject? = null) :
    IOException(message)

fun sha256Hex(bytes: ByteArray): String =
    MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it) }

/**
 * Trusts exactly one certificate: the PC's, whose SHA-256 fingerprint came
 * from the QR code during pairing.  No certificate authority is involved, so
 * nobody else on the network can impersonate the PC or read the traffic.
 */
class PinnedTrustManager(private val fingerprint: String) : X509TrustManager {
    override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) {
        val leaf = chain?.firstOrNull() ?: throw CertificateException("no certificate")
        if (!sha256Hex(leaf.encoded).equals(fingerprint, ignoreCase = true))
            throw CertificateException("This is not the PC this phone was paired with")
    }

    override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) =
        throw CertificateException("not used")

    override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
}

fun pinnedClient(fingerprint: String, network: Network?, readTimeoutSec: Long = 300): OkHttpClient {
    val tm = PinnedTrustManager(fingerprint)
    val ssl = SSLContext.getInstance("TLS").apply { init(null, arrayOf(tm), null) }
    return OkHttpClient.Builder()
        .sslSocketFactory(ssl.socketFactory, tm)
        // The certificate is pinned, so the host name (an IP address) is irrelevant; verify the pin again.
        .hostnameVerifier { _, session ->
            runCatching { sha256Hex(session.peerCertificates[0].encoded).equals(fingerprint, true) }
                .getOrDefault(false)
        }
        .apply { if (network != null) socketFactory(network.socketFactory) }
        .connectTimeout(4, TimeUnit.SECONDS)
        .readTimeout(readTimeoutSec, TimeUnit.SECONDS)
        .writeTimeout(120, TimeUnit.SECONDS)
        .retryOnConnectionFailure(false)
        .build()
}

/** Client for the Proto-link PC (see docs/PROTOCOL.md). */
class ServerApi(
    val host: String,
    val port: Int,
    fingerprint: String,
    private val auth: String?,
    network: Network?,
) {
    private val client = pinnedClient(fingerprint, network)
    private val base = "https://${if (host.contains(':')) "[$host]" else host}:$port/api/v1"
    private val json = "application/json".toMediaType()
    private val octets = "application/octet-stream".toMediaType()

    private fun request(path: String) = request((base + path).toHttpUrl())

    private fun request(url: HttpUrl) = Request.Builder().url(url).apply {
        if (auth != null) header("Authorization", "Bearer $auth")
    }

    private fun url(path: String, vararg query: Pair<String, String?>): HttpUrl =
        (base + path).toHttpUrl().newBuilder().apply {
            for ((k, v) in query) if (v != null) addQueryParameter(k, v)
        }.build()

    private fun Response.json(): JSONObject {
        val text = body?.string().orEmpty()
        val obj = runCatching { JSONObject(text) }.getOrElse { JSONObject() }
        if (!isSuccessful) throw ApiException(code, obj.optString("error", "http_$code"),
            obj.optString("message", "HTTP $code"), obj)
        return obj
    }

    private fun get(path: String) = client.newCall(request(path).get().build()).execute().use { it.json() }
    private fun post(path: String, body: JSONObject = JSONObject()) =
        client.newCall(request(path).post(body.toString().toRequestBody(json)).build()).execute().use { it.json() }

    fun hello() = get("/hello")

    fun pair(token: String, deviceName: String, model: String, os: String, phoneId: String) = post("/pair", JSONObject()
        .put("phone_id", phoneId).put("token", token).put("device_name", deviceName).put("model", model).put("os", os))

    fun sessionStart(replaceVideos: Boolean, manual: Boolean, phoneId: String) =
        post("/session/start", JSONObject().put("replace_videos", replaceVideos).put("manual", manual).put("phone_id", phoneId))

    fun sessionFinish(status: String, stats: JSONObject) =
        post("/session/finish", JSONObject().put("status", status).put("stats", stats))

    data class Check(val path: String, val sha256: String, val size: Long, val category: String)

    /** Returns path -> "have" | "need" | "invalid". */
    fun check(files: List<Check>): Map<String, String> {
        val arr = JSONArray()
        files.forEach {
            arr.put(JSONObject().put("path", it.path).put("sha256", it.sha256).put("size", it.size)
                .put("category", it.category))
        }
        val res = post("/files/check", JSONObject().put("files", arr)).getJSONArray("results")
        return (0 until res.length()).associate { res.getJSONObject(it).let { r -> r.getString("path") to r.getString("status") } }
    }

    /** One page of this phone's files that are missing or damaged on the PC: {checking, items:[{path, sha256}], next}. */
    fun lostFiles(after: String?) = client.newCall(request(url("/files/lost", "after" to after)).get().build())
        .execute().use { it.json() }

    /** One page of the files the PC believes to be on this phone. */
    fun knownFiles(after: String?) = client.newCall(request(url("/files/known", "after" to after)).get().build())
        .execute().use { it.json() }

    fun reportDeleted(paths: List<String>) = post("/files/deleted", JSONObject().put("paths", JSONArray(paths)))

    /** Returns (upload id, offset the PC already has). */
    fun createUpload(path: String, category: String, size: Long, mtimeMs: Long, sha256: String): Pair<String, Long> {
        val r = post("/uploads", JSONObject().put("path", path).put("category", category).put("size", size)
            .put("mtime", mtimeMs / 1000.0).put("sha256", sha256))
        return r.getString("id") to r.getLong("offset")
    }

    fun uploadOffset(id: String): Long = get("/uploads/$id").getLong("offset")

    /** Streams file[offset until end] to the PC; returns the PC's new offset. */
    fun uploadData(id: String, file: File, offset: Long, length: Long, cancelled: () -> Boolean,
                   onBytes: (Long) -> Unit): Long {
        val body = object : RequestBody() {
            override fun contentType() = octets
            override fun contentLength() = length
            override fun writeTo(sink: BufferedSink) {
                FileInputStream(file).use { input ->
                    input.channel.position(offset)
                    val buf = ByteArray(256 * 1024)
                    var left = length
                    while (left > 0) {
                        if (cancelled()) throw IOException("cancelled")
                        val n = input.read(buf, 0, minOf(buf.size.toLong(), left).toInt())
                        if (n < 0) throw IOException("file shrank while uploading")
                        sink.write(buf, 0, n)
                        left -= n
                        onBytes(n.toLong())
                    }
                }
            }
        }
        val req = request("/uploads/$id").header("X-Upload-Offset", offset.toString()).put(body).build()
        return client.newCall(req).execute().use { it.json() }.getLong("offset")
    }

    fun completeUpload(id: String) = post("/uploads/$id/complete")

    fun transcodes() = get("/transcodes")

    /** Downloads the small copy of a video, resuming at dest.length(). */
    fun downloadTranscode(sha: String, dest: File, cancelled: () -> Boolean, onBytes: (Long) -> Unit) =
        download(url("/transcodes/$sha/download"), dest, cancelled, onBytes)

    // ------------------------------------------------------------------ restore
    /** Backups on the PC this phone may restore (its own, or every phone's if the PC allows it). */
    fun restoreSources() = get("/restore/sources")

    /** One page of a backup's file list; "next" is the cursor for the following page (null at the end). */
    fun restoreManifest(source: String, categories: Collection<String>, after: String?,
                        includeDeleted: Boolean = false): JSONObject =
        client.newCall(request(url("/restore/$source/manifest", "categories" to categories.joinToString(","),
            "after" to after, "limit" to "2000", "deleted" to if (includeDeleted) "1" else null)).get().build())
            .execute().use { it.json() }

    /** One folder of a backup: its folders, and 500 of its files from [offset] on, newest first.
     *  With [search]: the files in it and below whose path contains every word. */
    fun restoreBrowse(source: String, path: String, search: String, onlyDeleted: Boolean, categories: Collection<String>,
                      offset: Int): JSONObject =
        client.newCall(request(url("/restore/$source/browse", "path" to path, "search" to search,
            "deleted" to if (onlyDeleted) "1" else null, "categories" to categories.joinToString(","),
            "offset" to offset.toString(), "limit" to "500")).get().build()).execute().use { it.json() }

    /** The first [bytes] bytes of a backed-up file, for a preview. */
    fun restoreStart(source: String, path: String, bytes: Int): ByteArray =
        client.newCall(request(url("/restore/$source/file", "path" to path)).header("Range", "bytes=0-${maxOf(bytes, 1) - 1}")
            .get().build()).execute().use { r ->
            if (!r.isSuccessful) r.json()
            r.body!!.bytes()
        }

    /** Downloads one backed-up file (or its phone-sized copy), resuming at dest.length().
     *  [verify]: what came last time was wrong, so the PC checks its copy first and uses another one if needed. */
    fun downloadRestoreFile(source: String, path: String, small: Boolean, dest: File, verify: Boolean,
                            cancelled: () -> Boolean, onBytes: (Long) -> Unit) =
        download(url("/restore/$source/file", "path" to path, "small" to if (small) "1" else null,
            "verify" to if (verify) "1" else null), dest, cancelled, onBytes)

    private fun download(url: HttpUrl, dest: File, cancelled: () -> Boolean, onBytes: (Long) -> Unit) {
        val start = if (dest.exists()) dest.length() else 0L
        val req = request(url).header("Range", "bytes=$start-").get().build()
        client.newCall(req).execute().use { resp ->
            if (!resp.isSuccessful) resp.json()
            val append = resp.code == 206
            FileOutputStream(dest, append).use { out ->
                val input = resp.body!!.byteStream()
                val buf = ByteArray(256 * 1024)
                while (true) {
                    if (cancelled()) throw IOException("cancelled")
                    val n = input.read(buf)
                    if (n < 0) break
                    out.write(buf, 0, n)
                    onBytes(n.toLong())
                }
                out.fd.sync()
            }
        }
    }

    // --------------------------------------------------------------- phone link
    private val linkClient by lazy {
        // The PC sends something at least every 40 seconds.
        client.newBuilder().readTimeout(100, TimeUnit.SECONDS).build()
    }
    @Volatile private var linkCall: okhttp3.Call? = null

    /** Opens the stream of messages from the PC. The caller closes the response. */
    fun openLink(): Response {
        val call = linkClient.newCall(request("/link/stream").get().build())
        linkCall = call
        val r = call.execute()
        if (!r.isSuccessful) r.use { it.json() }
        return r
    }

    fun closeLink() = linkCall?.cancel()

    fun linkEvents(events: JSONArray) = post("/link/events", JSONObject().put("events", events))

    /** Like [linkEvents], but fails within seconds when the PC is asleep or gone. */
    fun linkTell(events: JSONArray) {
        val body = JSONObject().put("events", events).toString().toRequestBody(json)
        client.newBuilder().callTimeout(8, TimeUnit.SECONDS).build()
            .newCall(request("/link/events").post(body).build()).execute().use { it.json() }
    }

    /** Announces a file this phone wants to send; returns the id for [linkUpload]. */
    fun linkAnnounce(name: String, size: Long): String =
        post("/link/transfers", JSONObject().put("name", name).put("size", size)).getString("id")

    fun linkUpload(id: String, input: java.io.InputStream, length: Long) {
        val body = object : RequestBody() {
            override fun contentType() = octets
            override fun contentLength() = length
            override fun writeTo(sink: BufferedSink) {
                val buf = ByteArray(256 * 1024)
                var left = length
                while (left > 0) {
                    val n = input.read(buf, 0, minOf(buf.size.toLong(), left).toInt())
                    if (n < 0) throw IOException("The file changed while it was being sent.")
                    sink.write(buf, 0, n)
                    left -= n
                }
            }
        }
        client.newCall(request("/link/transfers/$id").put(body).build()).execute().use { it.json() }
    }

    fun linkDownload(id: String, out: java.io.OutputStream) =
        client.newCall(request("/link/transfers/$id").get().build()).execute().use { r ->
            if (!r.isSuccessful) r.json()
            r.body!!.byteStream().copyTo(out, 256 * 1024)
        }

    /** Tells the PC whether a file it offered was stored. */
    fun linkResult(id: String, error: String?) =
        post("/link/transfers/$id/result", JSONObject().apply { if (error != null) put("error", error) })

    fun transcodeReplaced(sha: String) = post("/transcodes/$sha/replaced")
    fun transcodeDiscard(sha: String) = post("/transcodes/$sha/discard")
}
