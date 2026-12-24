package io.github.homebound.link

import android.annotation.SuppressLint
import android.app.PendingIntent
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.media.MediaScannerConnection
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import android.webkit.MimeTypeMap
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import io.github.homebound.R
import io.github.homebound.backup.Notifications
import io.github.homebound.backup.Volumes
import io.github.homebound.backup.sha256File
import io.github.homebound.net.ServerApi
import io.github.homebound.util.Permissions
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.IOException

/** The phone's files for the PC. Paths look like in backups: "primary/DCIM/Camera". */
object Files {
    fun resolve(ctx: Context, path: String): File {
        val volume = Volumes.list(ctx).firstOrNull { it.id == path.substringBefore('/') } ?: throw IOException("This storage is not available.")
        val root = volume.root.canonicalFile
        val f = File(volume.root, path.substringAfter('/', "")).canonicalFile
        if (f != root && !f.path.startsWith(root.path + File.separator)) throw IOException("This folder is not available.")
        return f
    }

    fun list(ctx: Context, path: String): JSONObject {
        val entries = JSONArray()
        if (path.isEmpty()) {
            for (v in Volumes.list(ctx)) entries.put(JSONObject().put("path", v.id).put("dir", true)
                .put("name", if (v.id == "primary") "Internal storage" else "SD card"))
        } else {
            val children = resolve(ctx, path).listFiles() ?: throw IOException("Android doesn't allow access to this folder.")
            children.filter { !it.name.startsWith(".") }
                .sortedWith(compareBy<File> { !it.isDirectory }.thenBy(String.CASE_INSENSITIVE_ORDER) { it.name })
                .take(5000).forEach { f ->
                    entries.put(JSONObject().put("name", f.name).put("path", "$path/${f.name}").put("dir", f.isDirectory)
                        .put("size", if (f.isDirectory) 0 else f.length()).put("time", f.lastModified()))
                }
        }
        return JSONObject().put("entries", entries)
    }

    private fun free(dir: File, name: String): File {
        val clean = name.replace(Regex("[\\\\/:*?\"<>|\u0000-\u001f]"), "_").trim('.', ' ').ifEmpty { "file" }.takeLast(200)
        val stem = clean.substringBeforeLast('.')
        val ext = clean.substringAfterLast('.', "").let { if (it.isEmpty()) "" else ".$it" }
        return generateSequence(1) { it + 1 }.map { File(dir, if (it == 1) clean else "$stem ($it)$ext") }.first { !it.exists() }
    }

    /** Stores a file the PC sends, by default in Download. Nothing is overwritten. */
    fun receive(ctx: Context, api: ServerApi, m: JSONObject) {
        val id = m.getString("transfer")
        val name = m.getString("name")
        try {
            val folder = m.optString("folder")
            if (Permissions.hasStorage(ctx)) {
                val dir = if (folder.isEmpty()) Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS)
                    else resolve(ctx, folder)
                dir.mkdirs()
                val sha = m.optString("sha256")   // the PC puts a file from the backup back
                if (sha.isNotEmpty() && File(dir, name).let { it.isFile && it.length() == m.getLong("size") && sha256File(it) == sha })
                    throw IOException("$name is already on the phone.")
                // The ending keeps half-finished files out of backups.
                val part = File.createTempFile("receiving-", ".homebound-part", dir)
                try {
                    part.outputStream().use { api.linkDownload(id, it) }
                    if (part.length() != m.getLong("size")) throw IOException("The connection was interrupted.")
                    val dest = synchronized(this) { free(dir, name).also { if (!part.renameTo(it)) throw IOException("The file can't be saved.") } }
                    m.optDouble("mtime").takeIf { it > 0 }?.let { dest.setLastModified((it * 1000).toLong()) }
                    api.linkResult(id, null)
                    MediaScannerConnection.scanFile(ctx, arrayOf(dest.path), null) { _, uri -> notify(ctx, dest.name, uri) }
                } finally {
                    part.delete()
                }
            } else {
                if (folder.isNotEmpty() || Build.VERSION.SDK_INT < 29) throw IOException("Allow access to files in the app on the phone first.")
                val cr = ctx.contentResolver
                val uri = cr.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, ContentValues().apply {
                    put(MediaStore.Downloads.DISPLAY_NAME, name)
                    MimeTypeMap.getSingleton().getMimeTypeFromExtension(name.substringAfterLast('.', "").lowercase())
                        ?.let { put(MediaStore.Downloads.MIME_TYPE, it) }
                    put(MediaStore.Downloads.IS_PENDING, 1)
                }) ?: throw IOException("The file can't be saved.")
                try {
                    cr.openOutputStream(uri)!!.use { api.linkDownload(id, it) }
                    cr.update(uri, ContentValues().apply { put(MediaStore.Downloads.IS_PENDING, 0) }, null, null)
                } catch (e: Exception) {
                    cr.delete(uri, null, null)
                    throw e
                }
                api.linkResult(id, null)
                notify(ctx, name, uri)
            }
        } catch (e: Exception) {
            runCatching { api.linkResult(id, e.message ?: "The phone couldn't save the file.") }
            throw e
        }
    }

    @SuppressLint("MissingPermission")
    private fun notify(ctx: Context, name: String, uri: Uri?) {
        if (!Permissions.hasNotifications(ctx)) return
        val b = NotificationCompat.Builder(ctx, Notifications.CHANNEL_RESULTS).setSmallIcon(R.drawable.ic_notification)
            .setContentTitle("Received from the PC").setContentText(name).setAutoCancel(true)
        if (uri != null) b.setContentIntent(PendingIntent.getActivity(ctx, uri.hashCode(), Intent(Intent.ACTION_VIEW)
            .setDataAndType(uri, ctx.contentResolver.getType(uri))
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK), PendingIntent.FLAG_IMMUTABLE))
        NotificationManagerCompat.from(ctx).notify(name.hashCode(), b.build())
    }
}
