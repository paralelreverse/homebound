package io.github.homebound.link

import android.app.Activity
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.ParcelFileDescriptor
import android.provider.OpenableColumns
import android.widget.Toast
import androidx.core.content.IntentCompat
import io.github.homebound.data.ActivityLog
import io.github.homebound.data.Settings
import java.io.File
import java.io.FileInputStream
import java.util.concurrent.Executors

object Clipboard {
    fun set(ctx: Context, text: String) {
        ctx.getSystemService(ClipboardManager::class.java).setPrimaryClip(ClipData.newPlainText("From the PC", text))
        toast(ctx, "Text from the PC copied")
    }

    fun toast(ctx: Context, text: String) {
        val app = ctx.applicationContext
        Handler(Looper.getMainLooper()).post { Toast.makeText(app, text, Toast.LENGTH_SHORT).show() }
    }
}

/** Sends files to the PC's Downloads folder. */
object Sender {
    private val queue = Executors.newSingleThreadExecutor()

    private class Outgoing(val name: String, val size: Long, val fd: ParcelFileDescriptor)

    private fun open(ctx: Context, uri: Uri): Outgoing? = runCatching {
        var name = uri.lastPathSegment?.substringAfterLast('/') ?: "file"
        ctx.contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use {
            if (it.moveToFirst()) it.getString(0)?.let { n -> name = n }
        }
        val fd = ctx.contentResolver.openFileDescriptor(uri, "r")!!
        Outgoing(name, fd.statSize, fd)
    }.getOrNull()

    /** Opens the files right away: the permission to read them ends with the calling screen. */
    fun send(ctx: Context, uris: List<Uri>) {
        val app = ctx.applicationContext
        val pc = Settings(app).serverName
        val files = uris.mapNotNull { open(app, it) }
        if (files.size < uris.size) Clipboard.toast(app, "${uris.size - files.size} files can't be read")
        if (files.isEmpty()) return
        Clipboard.toast(app, if (files.size == 1) "Sending ${files[0].name} to $pc…" else "Sending ${files.size} files to $pc…")
        queue.execute {
            var sent = 0
            var error: String? = null
            for (f in files) f.fd.use { fd ->
                try {
                    val api = Link.api ?: throw java.io.IOException("$pc is not connected")
                    if (f.size >= 0) FileInputStream(fd.fileDescriptor).use { api.linkUpload(api.linkAnnounce(f.name, f.size), it, f.size) }
                    else {  // some apps don't say how large it is
                        val tmp = File.createTempFile("share", null, app.cacheDir)
                        try {
                            FileInputStream(fd.fileDescriptor).use { i -> tmp.outputStream().use { i.copyTo(it) } }
                            tmp.inputStream().use { api.linkUpload(api.linkAnnounce(f.name, tmp.length()), it, tmp.length()) }
                        } finally {
                            tmp.delete()
                        }
                    }
                    sent++
                } catch (e: Exception) {
                    error = e.message
                }
            }
            val result = if (error == null) "Sent to $pc" else "Sent $sent of ${files.size} files: $error"
            ActivityLog.add(app, if (files.size == 1 && error == null) "Sent ${files[0].name} to $pc" else result)
            Clipboard.toast(app, result)
        }
    }

    fun sendText(ctx: Context, text: String) {
        Link.send(Link.event("share").put("text", text))
        Clipboard.toast(ctx, "Sent to ${Settings(ctx).serverName}")
    }
}

/** "Share" -> Mobile Link in any app. */
class ShareActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val s = Settings(this)
        if (!s.isPaired) Clipboard.toast(this, "Pair this phone with your PC first")
        else if (!Link.isConnected) {
            Clipboard.toast(this, "${s.serverName} is not connected. Try again in a moment.")
            Link.check(this)
        } else {
            val uris = when (intent.action) {
                Intent.ACTION_SEND_MULTIPLE -> IntentCompat.getParcelableArrayListExtra(intent, Intent.EXTRA_STREAM, Uri::class.java).orEmpty()
                else -> listOfNotNull(IntentCompat.getParcelableExtra(intent, Intent.EXTRA_STREAM, Uri::class.java))
            }
            val text = intent.getCharSequenceExtra(Intent.EXTRA_TEXT)?.toString()
            if (uris.isNotEmpty()) Sender.send(this, uris) else if (!text.isNullOrBlank()) Sender.sendText(this, text)
        }
        finish()
    }
}

/** Android only lets an app read the clipboard while it is in front, so this one is, for a moment. */
class ClipboardActivity : Activity() {
    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (!hasFocus || isFinishing) return
        val text = getSystemService(ClipboardManager::class.java).primaryClip?.takeIf { it.itemCount > 0 }
            ?.getItemAt(0)?.coerceToText(this)?.toString()
        when {
            text.isNullOrEmpty() -> Clipboard.toast(this, "The clipboard is empty")
            !Link.isConnected -> Clipboard.toast(this, "${Settings(this).serverName} is not connected")
            else -> {
                Link.send(Link.event("clipboard").put("text", text))
                Clipboard.toast(this, "Clipboard sent to ${Settings(this).serverName}")
            }
        }
        finish()
    }
}
