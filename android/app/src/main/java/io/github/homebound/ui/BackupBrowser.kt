package io.github.homebound.ui

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Matrix
import android.media.ExifInterface
import android.text.format.DateUtils
import android.util.LruCache
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.systemBarsPadding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Button
import androidx.compose.material3.Checkbox
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.FilterChip
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import io.github.homebound.backup.formatBytes
import io.github.homebound.data.Category
import io.github.homebound.net.ApiException
import io.github.homebound.net.ServerApi
import io.github.homebound.restore.RestoreEngine
import io.github.homebound.restore.RestoreRequest
import io.github.homebound.util.Permissions
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayInputStream
import kotlin.coroutines.coroutineContext

private class BackupFolder(o: JSONObject) {
    val name: String = o.getString("name")
    val path: String = o.getString("path")
    val files = o.getInt("files")
    val bytes = o.getLong("bytes")
}

/** A file in the backup. [json] is what the restore needs to fetch and check it. */
private class BackupFile(val json: JSONObject) {
    val path: String = json.getString("path")
    val name = path.substringAfterLast('/')
    val category: String = json.getString("category")
    val size = json.getLong("size")
    val time = (json.getDouble("mtime") * 1000).toLong()
    val deleted = json.optBoolean("deleted")
    val sha: String = json.getString("sha256")
    val smallSize = json.optJSONObject("small")?.takeIf { it.optBoolean("available", true) }?.getLong("size")
    val isPicture get() = category == Category.PHOTOS.key
}

private fun placeName(id: String) = when {
    id == "primary" -> "Internal storage"
    id.startsWith("sd-") -> "SD card"
    else -> id
}

private fun files(n: Int) = "$n file${if (n == 1) "" else "s"}"

/** Small pictures of photos in the backup. */
private object Previews {
    private val cache = object : LruCache<String, Bitmap>(24 shl 20) {
        override fun sizeOf(key: String, value: Bitmap) = value.byteCount
    }
    private val slots = Semaphore(3)
    private const val HEAD = 128 * 1024          // most cameras store a small picture at the start of the file
    private const val MAX_WHOLE = 12L shl 20

    fun cached(f: BackupFile): Bitmap? = cache.get(f.sha)

    suspend fun small(api: ServerApi, source: String, f: BackupFile): Bitmap? = cached(f) ?: slots.withPermit {
        load { stored(api.restoreStart(source, f.path, HEAD)) ?: if (f.size <= MAX_WHOLE)
            decode(api.restoreStart(source, f.path, f.size.toInt()), 160) else null }?.also { cache.put(f.sha, it) }
    }

    suspend fun large(api: ServerApi, source: String, f: BackupFile): Bitmap? =
        if (f.size > 4 * MAX_WHOLE) null else load { decode(api.restoreStart(source, f.path, f.size.toInt()), 1000) }

    private suspend fun load(block: () -> Bitmap?): Bitmap? = withContext(Dispatchers.IO) {
        ensureActive()
        try { block() } catch (e: Exception) { null } catch (e: OutOfMemoryError) { null }
    }

    private fun exif(bytes: ByteArray) = runCatching { ExifInterface(ByteArrayInputStream(bytes)) }.getOrNull()

    private fun stored(head: ByteArray): Bitmap? = exif(head)?.let { e -> e.thumbnailBitmap?.let { turned(it, e) } }

    private fun decode(bytes: ByteArray, atLeast: Int): Bitmap? {
        val o = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeByteArray(bytes, 0, bytes.size, o)
        var s = 1
        while (minOf(o.outWidth, o.outHeight) / (s * 2) >= atLeast) s *= 2
        val b = BitmapFactory.decodeByteArray(bytes, 0, bytes.size, BitmapFactory.Options().apply { inSampleSize = s }) ?: return null
        return exif(bytes)?.let { turned(b, it) } ?: b
    }

    private fun turned(b: Bitmap, e: ExifInterface): Bitmap {
        val degrees = when (e.getAttributeInt(ExifInterface.TAG_ORIENTATION, 0)) {
            ExifInterface.ORIENTATION_ROTATE_90 -> 90f
            ExifInterface.ORIENTATION_ROTATE_180 -> 180f
            ExifInterface.ORIENTATION_ROTATE_270 -> 270f
            else -> return b
        }
        return Bitmap.createBitmap(b, 0, 0, b.width, b.height, Matrix().apply { postRotate(degrees) }, true)
    }
}

/** Looks through a backup folder by folder, or searches it, to bring back single files. */
@Composable
internal fun BackupBrowser(serverName: String, source: Source, connection: ServerApi, onDismiss: () -> Unit,
                           onStart: (RestoreRequest, JSONArray) -> Unit) {
    val ctx = LocalContext.current
    var api by remember { mutableStateOf<ServerApi?>(connection) }
    var top by remember { mutableStateOf("") }        // a phone without SD card starts in its internal storage
    var path by remember { mutableStateOf("") }
    var search by remember { mutableStateOf("") }
    var onlyDeleted by remember { mutableStateOf(false) }
    var page by remember { mutableIntStateOf(0) }
    val folders = remember { mutableStateListOf<BackupFolder>() }
    val files = remember { mutableStateListOf<BackupFile>() }
    var more by remember { mutableStateOf(false) }
    var loading by remember { mutableStateOf(true) }
    var error by remember { mutableStateOf<String?>(null) }
    var retry by remember { mutableIntStateOf(0) }
    val picked = remember { mutableStateMapOf<String, BackupFile>() }
    var small by remember { mutableStateOf(true) }
    var shown by remember { mutableStateOf<BackupFile?>(null) }

    fun show(folder: String) { path = folder; page = 0 }
    fun back() {
        when {
            search.isNotEmpty() -> { search = ""; page = 0 }
            path == top -> onDismiss()
            else -> show(path.substringBeforeLast('/', ""))
        }
    }

    LaunchedEffect(path, search, onlyDeleted, page, retry) {
        loading = true
        error = null
        if (page == 0) {
            folders.clear(); files.clear(); more = false
            if (search.isNotEmpty()) delay(400)       // wait until the word is typed
        }
        val offset = files.size
        val result = withContext(Dispatchers.IO) {
            runCatching {
                val a = api ?: RestoreEngine.connect(ctx) ?: error("$serverName is not reachable. Connect to the same Wi-Fi.")
                a to a.restoreBrowse(source.id, path, search, onlyDeleted, RestoreEngine.FILE_CATEGORIES, offset)
            }
        }
        coroutineContext.ensureActive()               // another folder was opened meanwhile
        result.onSuccess { (a, r) ->
            api = a
            val dirs = r.getJSONArray("folders").let { l -> (0 until l.length()).map { BackupFolder(l.getJSONObject(it)) } }
            val found = r.getJSONArray("files").let { l -> (0 until l.length()).map { BackupFile(l.getJSONObject(it)) } }
            if (path.isEmpty() && top.isEmpty() && search.isEmpty() && dirs.size == 1 && found.isEmpty()) {
                top = dirs[0].path
                show(top)
                return@LaunchedEffect
            }
            if (page == 0) folders.addAll(dirs)
            val known = files.mapTo(HashSet()) { it.path }   // a backup may have added files since the page before
            files.addAll(found.filter { it.path !in known })
            more = r.optBoolean("more")
        }.onFailure {
            error = if ((it as? ApiException)?.error == "not_found") "Update Proto-link on $serverName first: this version can't show single files."
                else it.message ?: "The backup can't be read."
        }
        loading = false
    }

    Dialog(onDismissRequest = ::back, properties = DialogProperties(usePlatformDefaultWidth = false,
        dismissOnClickOutside = false, decorFitsSystemWindows = false)) {
        Surface(Modifier.fillMaxSize()) {
            Column(Modifier.systemBarsPadding().imePadding()) {
                Row(Modifier.fillMaxWidth().padding(start = 4.dp, end = 4.dp, top = 8.dp), verticalAlignment = Alignment.CenterVertically) {
                    TextButton(onClick = ::back) { Text(if (path == top && search.isEmpty()) "Close" else "‹ Back") }
                    Column(Modifier.weight(1f).padding(horizontal = 4.dp)) {
                        Text("${source.name}'s backup", style = MaterialTheme.typography.titleMedium, maxLines = 1, overflow = TextOverflow.Ellipsis)
                        val parts = path.split('/').filter { it.isNotEmpty() }
                        Text(if (parts.isEmpty()) "All files" else (listOf(placeName(parts[0])) + parts.drop(1)).joinToString(" › "),
                            style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant,
                            maxLines = 2, overflow = TextOverflow.Ellipsis)
                    }
                }
                OutlinedTextField(search, { search = it; page = 0 }, Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 4.dp),
                    singleLine = true, label = { Text(if (path == top) "Search" else "Search in this folder") })
                Row(Modifier.fillMaxWidth().padding(horizontal = 16.dp), verticalAlignment = Alignment.CenterVertically) {
                    FilterChip(selected = onlyDeleted, onClick = { onlyDeleted = !onlyDeleted; page = 0 },
                        label = { Text("Only deleted from the phone") })
                    Box(Modifier.weight(1f))
                    if (files.isNotEmpty()) {
                        val all = files.all { it.path in picked }
                        TextButton(onClick = { for (f in files) if (all) picked.remove(f.path) else picked[f.path] = f }) {
                            Text(if (all) "Select none" else "Select all")
                        }
                    }
                }
                LazyColumn(Modifier.weight(1f).fillMaxWidth()) {
                    items(folders, key = { "d" + it.path }) { d ->
                        Row(Modifier.fillMaxWidth().clickable { show(d.path) }.padding(horizontal = 16.dp, vertical = 10.dp),
                            verticalAlignment = Alignment.CenterVertically) {
                            Text("📁", Modifier.padding(end = 16.dp), style = MaterialTheme.typography.headlineSmall)
                            Column(Modifier.weight(1f)) {
                                Text(if (path.isEmpty()) placeName(d.name) else d.name, maxLines = 1, overflow = TextOverflow.Ellipsis)
                                Text("${files(d.files)} · ${formatBytes(d.bytes)}", style = MaterialTheme.typography.bodySmall,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant)
                            }
                            Text("›", style = MaterialTheme.typography.titleLarge)
                        }
                    }
                    items(files, key = { "f" + it.path }) { f ->
                        fun toggle() { if (picked.remove(f.path) == null) picked[f.path] = f }
                        Row(Modifier.fillMaxWidth().clickable(onClick = ::toggle).padding(start = 16.dp, end = 4.dp, top = 4.dp, bottom = 4.dp),
                            verticalAlignment = Alignment.CenterVertically) {
                            Preview(api, source.id, f) { shown = f }
                            Column(Modifier.weight(1f).padding(start = 12.dp)) {
                                Text(f.name, maxLines = 1, overflow = TextOverflow.Ellipsis)
                                Text("${formatBytes(f.size)} · " + DateUtils.formatDateTime(ctx, f.time, DateUtils.FORMAT_SHOW_DATE or
                                    DateUtils.FORMAT_SHOW_YEAR or DateUtils.FORMAT_SHOW_TIME or DateUtils.FORMAT_ABBREV_MONTH),
                                    style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                                if (f.deleted) Text("Deleted from the phone", style = MaterialTheme.typography.bodySmall,
                                    color = MaterialTheme.colorScheme.error)
                                if (search.isNotEmpty()) Text(f.path.substringAfter('/').substringBeforeLast('/', ""),
                                    style = MaterialTheme.typography.bodySmall, maxLines = 1, overflow = TextOverflow.Ellipsis)
                            }
                            Checkbox(checked = f.path in picked, onCheckedChange = { toggle() })
                        }
                    }
                    item(key = "end") {
                        Box(Modifier.fillMaxWidth().padding(16.dp), contentAlignment = Alignment.Center) {
                            when {
                                error != null -> Column(horizontalAlignment = Alignment.CenterHorizontally) {
                                    Text(error!!, color = MaterialTheme.colorScheme.error)
                                    TextButton(onClick = { api = null; retry++ }) { Text("Try again") }
                                }
                                loading -> CircularProgressIndicator()
                                more -> LaunchedEffect(files.size) { page++ }     // scrolled to the end
                                folders.isEmpty() && files.isEmpty() -> Text(
                                    if (search.isNotEmpty()) "Nothing found" else if (onlyDeleted) "Nothing here was deleted from the phone"
                                    else "There are no files here", color = MaterialTheme.colorScheme.onSurfaceVariant)
                            }
                        }
                    }
                }
                HorizontalDivider()
                Column(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 8.dp)) {
                    if (picked.isEmpty()) {
                        Text("Choose the files you want back. They go into the folder where they were, and nothing on this phone is replaced.",
                            style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                    } else {
                        val smaller = picked.values.any { it.smallSize != null }
                        if (smaller) Row(verticalAlignment = Alignment.CenterVertically) {
                            Column(Modifier.weight(1f)) {
                                Text("Phone-sized videos")
                                Text("Get the 1080p copies; the 4K originals stay on $serverName",
                                    style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                            }
                            Switch(checked = small, onCheckedChange = { small = it })
                        }
                        val storage = Permissions.hasStorage(ctx)
                        if (!storage) Text("Allow “All files access” first (Permissions card) so files can be put back.",
                            style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.error)
                        Row(verticalAlignment = Alignment.CenterVertically) {
                            Text("${files(picked.size)} · " + formatBytes(picked.values.sumOf { if (small && it.smallSize != null) it.smallSize else it.size }),
                                Modifier.weight(1f), fontWeight = FontWeight.Medium)
                            TextButton(onClick = { picked.clear() }) { Text("Clear") }
                            Button(enabled = storage, onClick = {
                                onStart(RestoreRequest(source.id, source.name, emptySet(), small, picked = true),
                                    JSONArray(picked.values.map { it.json }))
                            }) { Text("Restore") }
                        }
                    }
                }
            }
        }
    }
    shown?.let { f -> LargePreview(api, source.id, f) { shown = null } }
}

@Composable
private fun Preview(api: ServerApi?, source: String, f: BackupFile, onClick: () -> Unit) = key(f.sha) {
    var picture by remember { mutableStateOf(if (f.isPicture) Previews.cached(f) else null) }
    if (f.isPicture && picture == null && api != null) LaunchedEffect(api) {
        delay(150)                                    // not for files that are only scrolled past
        picture = Previews.small(api, source, f)
    }
    val shape = RoundedCornerShape(8.dp)
    Box(Modifier.size(52.dp).clip(shape).background(MaterialTheme.colorScheme.surfaceVariant)
        .then(if (f.isPicture) Modifier.clickable(onClickLabel = "Show larger", onClick = onClick) else Modifier),
        contentAlignment = Alignment.Center) {
        val b = picture
        if (b != null) Image(b.asImageBitmap(), "Show ${f.name} larger", Modifier.fillMaxSize(), contentScale = ContentScale.Crop)
        else Text(when (f.category) {
            Category.PHOTOS.key -> "🖼"
            Category.VIDEOS.key -> "🎬"
            Category.MUSIC.key -> "🎵"
            else -> "📄"
        }, style = MaterialTheme.typography.titleLarge)
    }
}

@Composable
private fun LargePreview(api: ServerApi?, source: String, f: BackupFile, onDismiss: () -> Unit) {
    var picture by remember { mutableStateOf<Bitmap?>(null) }
    var done by remember { mutableStateOf(false) }
    LaunchedEffect(f.sha) {
        if (api != null) picture = Previews.large(api, source, f)
        done = true
    }
    Dialog(onDismissRequest = onDismiss, properties = DialogProperties(usePlatformDefaultWidth = false,
        decorFitsSystemWindows = false)) {
        Surface(Modifier.fillMaxSize().clickable(onClickLabel = "Close", onClick = onDismiss)) {
            Column(Modifier.systemBarsPadding().padding(12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Text(f.name, style = MaterialTheme.typography.titleMedium)
                Box(Modifier.weight(1f).fillMaxWidth(), contentAlignment = Alignment.Center) {
                    val b = picture
                    when {
                        b != null -> Image(b.asImageBitmap(), f.name, Modifier.fillMaxSize(), contentScale = ContentScale.Fit)
                        done -> Text("This picture can't be shown here, but it can be restored.")
                        else -> CircularProgressIndicator()
                    }
                }
                TextButton(onClick = onDismiss, Modifier.align(Alignment.End)) { Text("Close") }
            }
        }
    }
}
