package io.github.homebound.ui

import android.Manifest
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Environment
import android.provider.Settings as AndroidSettings
import android.text.format.DateUtils
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.Checkbox
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.core.content.FileProvider
import androidx.work.WorkInfo
import androidx.work.WorkManager
import io.github.homebound.backup.formatBytes
import io.github.homebound.data.Category
import io.github.homebound.restore.AppReinstaller
import io.github.homebound.restore.CalendarRestore
import io.github.homebound.restore.CallLogRestore
import io.github.homebound.net.ServerApi
import io.github.homebound.restore.RestoreEngine
import io.github.homebound.restore.RestoreRequest
import io.github.homebound.restore.RestoreState
import io.github.homebound.restore.RestoreWorker
import io.github.homebound.restore.SmsRole
import io.github.homebound.util.Permissions
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

private fun Context.startFirst(intents: List<Intent>) {
    for (i in intents) if (runCatching { startActivity(i) }.isSuccess) return
}

/** "Restore from a backup": choose a backup, watch the restore, then finish the steps that need the user. */
@Composable
fun RestoreCard(serverName: String, tick: Int) {
    val ctx = LocalContext.current
    val state = remember { RestoreState(ctx) }
    var refresh by remember { mutableIntStateOf(0) }
    val infos by remember { WorkManager.getInstance(ctx).getWorkInfosForUniqueWorkFlow(RestoreWorker.WORK) }
        .collectAsState(initial = emptyList())
    val work = infos.firstOrNull { !it.state.isFinished }
    var choosing by remember { mutableStateOf(false) }
    var browsing by remember { mutableStateOf<Pair<Source, ServerApi>?>(null) }
    val key = tick + refresh + infos.size + (infos.firstOrNull()?.state?.ordinal ?: 0)

    Card(Modifier.fillMaxWidth(), colors = if (state.active) CardDefaults.cardColors(
        containerColor = MaterialTheme.colorScheme.secondaryContainer) else CardDefaults.cardColors()) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            when {
                work != null -> RestoreProgress(state, work)
                remember(key) { state.active } -> RestoreSteps(state, key) { refresh++ }
                else -> {
                    Text("Restore from a backup", style = MaterialTheme.typography.titleMedium)
                    Text("Setting up a new phone? Bring back photos, videos, music, files, messages, call log, " +
                        "contacts, calendar and apps from a phone that was backed up to $serverName. " +
                        "Or get back single files, such as a photo you deleted.",
                        style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                    OutlinedButton(onClick = { choosing = true }) { Text("Choose a backup…") }
                }
            }
        }
    }
    if (choosing) RestoreChooser(serverName, onDismiss = { choosing = false },
        onBrowse = { source, api -> choosing = false; browsing = source to api }) { req ->
        choosing = false
        RestoreWorker.startFiles(ctx, req)
        refresh++
    }
    browsing?.let { (source, api) ->
        BackupBrowser(serverName, source, api, onDismiss = { browsing = null }) { req, files ->
            browsing = null
            RestoreWorker.startFiles(ctx, req, files)
            refresh++
        }
    }
}

@Composable
private fun RestoreProgress(state: RestoreState, work: WorkInfo) {
    val ctx = LocalContext.current
    val p = work.progress
    Text("Restoring ${state.sourceName}'s backup", style = MaterialTheme.typography.titleMedium)
    Text(p.getString("phase") ?: if (work.state == WorkInfo.State.ENQUEUED) "Waiting for Wi-Fi…" else "Starting…",
        fontWeight = FontWeight.Medium)
    val total = p.getInt("total", 0)
    val bytesTotal = p.getLong("bytesTotal", 0)
    val bytesDone = p.getLong("bytesDone", 0)
    if (total > 0) Text("${p.getInt("done", 0)} of $total files · ${formatBytes(bytesDone)} of ${formatBytes(bytesTotal)}",
        style = MaterialTheme.typography.bodySmall)
    p.getString("detail")?.takeIf { it.isNotEmpty() }?.let { Text(it, style = MaterialTheme.typography.bodySmall, maxLines = 1) }
    if (bytesTotal > 0) LinearProgressIndicator(progress = { (bytesDone.toFloat() / bytesTotal).coerceIn(0f, 1f) },
        modifier = Modifier.fillMaxWidth())
    else LinearProgressIndicator(Modifier.fillMaxWidth())
    Text("You can keep using the phone. If Wi-Fi drops, the restore continues where it stopped.",
        style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
    OutlinedButton(onClick = { WorkManager.getInstance(ctx).cancelWorkById(work.id) }) { Text("Stop") }
}

// ------------------------------------------------------------------ steps

@Composable
private fun RestoreSteps(state: RestoreState, key: Int, onChanged: () -> Unit) {
    val ctx = LocalContext.current
    val scope = rememberCoroutineScope()
    val installing by AppReinstaller.current.collectAsState()
    var busy by remember { mutableStateOf<String?>(null) }

    fun runStep(step: String, block: () -> String) {
        busy = step
        scope.launch {
            val result = withContext(Dispatchers.IO) { runCatching(block).getOrElse { "Failed: ${it.message}" } }
            state.markDone(step, result)
            busy = null
            onChanged()
        }
    }

    val callsPerm = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { ok ->
        if (ok) runStep(RestoreState.STEP_CALLS) { CallLogRestore.restore(ctx, state.stepFile(RestoreState.STEP_CALLS)) }
    }
    val calPerm = rememberLauncherForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) { r ->
        if (r.values.all { it }) runStep(RestoreState.STEP_CALENDAR) {
            CalendarRestore.restore(ctx, state.stepFile(RestoreState.STEP_CALENDAR))
        }
    }
    val smsRole = rememberLauncherForActivityResult(ActivityResultContracts.StartActivityForResult()) {
        if (SmsRole.isDefault(ctx)) RestoreWorker.startMessages(ctx)
        onChanged()
    }

    Text("Restored from ${state.sourceName}", style = MaterialTheme.typography.titleMedium)
    if (state.summary.isNotEmpty()) Text(state.summary, style = MaterialTheme.typography.bodySmall)
    if (!state.filesFinished) {
        Text("The restore was interrupted.", color = MaterialTheme.colorScheme.error)
    }

    val steps = remember(key) {
        listOf(RestoreState.STEP_CALLS, RestoreState.STEP_CALENDAR, RestoreState.STEP_CONTACTS,
            RestoreState.STEP_MESSAGES, RestoreState.STEP_APPS).filter { state.isPending(it) || state.isDone(it) }
    }
    if (steps.isNotEmpty()) {
        HorizontalDivider()
        Text("A few things need you to confirm:", fontWeight = FontWeight.Medium)
    }
    for (step in steps) {
        val done = state.isDone(step)
        val (title, help) = when (step) {
            RestoreState.STEP_CALLS -> "Call log" to "Needs permission to write the call log"
            RestoreState.STEP_CALENDAR -> "Calendar" to "Added as separate “(restored)” calendars"
            RestoreState.STEP_CONTACTS -> "Contacts" to "Opens your Contacts app to import them"
            RestoreState.STEP_MESSAGES -> "Messages" to
                "Android only lets the messaging app write messages, so Proto-link becomes it for a moment. " +
                "Switch back afterwards."
            else -> "Apps" to state.pendingApps.length().let { n -> "$n app${if (n == 1) "" else "s"}. " } +
                "Android asks you to confirm each one. " +
                "Their data (logins, settings) isn't part of the backup."
        }
        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            Column(Modifier.weight(1f)) {
                Text((if (done) "✓ " else "") + title, style = MaterialTheme.typography.bodyLarge)
                Text(if (done) state.result(step) else help, style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
            when {
                busy == step || (step == RestoreState.STEP_APPS && installing != null) ->
                    CircularProgressIndicator(Modifier.padding(start = 8.dp))
                done && step == RestoreState.STEP_MESSAGES && SmsRole.isDefault(ctx) ->
                    TextButton(onClick = { ctx.startFirst(SmsRole.giveBackIntents(ctx)) }) { Text("Switch back") }
                done -> {}
                else -> TextButton(onClick = {
                    when (step) {
                        RestoreState.STEP_CALLS -> callsPerm.launch(Manifest.permission.WRITE_CALL_LOG)
                        RestoreState.STEP_CALENDAR -> calPerm.launch(arrayOf(Manifest.permission.READ_CALENDAR,
                            Manifest.permission.WRITE_CALENDAR))
                        RestoreState.STEP_CONTACTS -> {
                            val uri = FileProvider.getUriForFile(ctx, "${ctx.packageName}.files",
                                state.stepFile(RestoreState.STEP_CONTACTS))
                            ctx.startFirst(listOf("text/x-vcard", "text/vcard").map {
                                Intent(Intent.ACTION_VIEW).setDataAndType(uri, it)
                                    .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                            })
                            state.markDone(step, "Handed to the Contacts app")
                            onChanged()
                        }
                        RestoreState.STEP_MESSAGES ->
                            if (SmsRole.isDefault(ctx)) RestoreWorker.startMessages(ctx)
                            else smsRole.launch(SmsRole.requestIntent(ctx))
                        else -> if (AppReinstaller.canInstall(ctx)) AppReinstaller.start(ctx)
                        else ctx.startFirst(listOf(Intent(AndroidSettings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                            Uri.parse("package:${ctx.packageName}"))))
                    }
                }) {
                    Text(when (step) {
                        RestoreState.STEP_CONTACTS -> "Import"
                        RestoreState.STEP_APPS -> if (AppReinstaller.canInstall(ctx)) "Reinstall" else "Allow"
                        else -> "Restore"
                    })
                }
            }
        }
        if (step == RestoreState.STEP_APPS && installing != null) {
            Text("Installing $installing…", style = MaterialTheme.typography.bodySmall)
        }
    }
    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        OutlinedButton(onClick = { state.clear(); onChanged() }) { Text("Done") }
    }
}

// --------------------------------------------------------------- chooser

internal data class CatInfo(val files: Int, val bytes: Long, val deletedFiles: Int, val deletedBytes: Long)

internal data class Source(val id: String, val name: String, val model: String, val lastBackup: Double,
                          val thisPhone: Boolean, val allowed: Boolean, val categories: Map<String, CatInfo>,
                          val smallVideoBytes: Long)

private fun parseSource(o: JSONObject): Source {
    val cats = HashMap<String, CatInfo>()
    o.optJSONObject("categories")?.let { c ->
        for (k in c.keys()) c.getJSONObject(k).let {
            cats[k] = CatInfo(it.getInt("files"), it.getLong("bytes"), it.optInt("deleted_files"), it.optLong("deleted_bytes"))
        }
    }
    return Source(o.getString("id"), o.getString("name"), o.optString("model"), o.optDouble("last_backup", 0.0)
        .let { if (it.isNaN()) 0.0 else it }, o.optBoolean("this_phone"), o.optBoolean("allowed"), cats,
        o.optLong("small_video_bytes"))
}

@Composable
private fun RestoreChooser(serverName: String, onDismiss: () -> Unit, onBrowse: (Source, ServerApi) -> Unit, onStart: (RestoreRequest) -> Unit) {
    val ctx = LocalContext.current
    var sources by remember { mutableStateOf<List<Source>?>(null) }
    var api by remember { mutableStateOf<ServerApi?>(null) }
    var error by remember { mutableStateOf<String?>(null) }
    var picked by remember { mutableStateOf<Source?>(null) }
    val selected = remember { mutableStateMapOf<String, Boolean>() }
    var small by remember { mutableStateOf(true) }
    var deleted by remember { mutableStateOf(false) }

    LaunchedEffect(Unit) {
        withContext(Dispatchers.IO) {
            runCatching {
                val a = RestoreEngine.connect(ctx) ?: error("$serverName is not reachable. Connect to the same Wi-Fi.")
                api = a
                val arr = a.restoreSources().getJSONArray("sources")
                (0 until arr.length()).map { parseSource(arr.getJSONObject(it)) }
            }.onSuccess { sources = it }.onFailure { error = it.message }
        }
    }

    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text(if (picked == null) "Choose a backup" else "Restore ${picked!!.name}") },
        text = {
            Column(Modifier.heightIn(max = 480.dp).verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(10.dp)) {
                val src = picked
                when {
                    error != null -> Text(error!!, color = MaterialTheme.colorScheme.error)
                    sources == null -> Row(verticalAlignment = Alignment.CenterVertically) {
                        CircularProgressIndicator(Modifier.padding(end = 12.dp)); Text("Asking $serverName…")
                    }
                    src == null -> {
                        val list = sources!!.filter { !(it.thisPhone && it.categories.isEmpty()) }
                        if (list.isEmpty()) Text("There are no backups on $serverName yet.")
                        for (s in list) {
                            val total = s.categories.values.sumOf { it.bytes }
                            Column(Modifier.fillMaxWidth().clickable(enabled = s.allowed) {
                                picked = s
                                selected.clear()
                                Category.entries.forEach { c -> selected[c.key] = (s.categories[c.key]?.files ?: 0) > 0 }
                                deleted = false
                            }.padding(vertical = 6.dp)) {
                                Text(s.name + if (s.thisPhone) " (this phone)" else "", fontWeight = FontWeight.Medium)
                                Text(if (s.allowed) "${formatBytes(total)} · last backup " +
                                    (if (s.lastBackup > 0) DateUtils.getRelativeTimeSpanString((s.lastBackup * 1000).toLong())
                                    else "never") + (if (s.model.isNotEmpty()) " · ${s.model}" else "")
                                else "Locked. On $serverName, allow this phone to restore other phones' backups " +
                                    "(Phones › “Restore others”), then try again.",
                                    style = MaterialTheme.typography.bodySmall,
                                    color = if (s.allowed) MaterialTheme.colorScheme.onSurfaceVariant
                                    else MaterialTheme.colorScheme.error)
                            }
                        }
                    }
                    else -> {
                        if (RestoreEngine.FILE_CATEGORIES.any { k -> src.categories[k].let { it != null && it.files + it.deletedFiles > 0 } }) {
                            OutlinedButton(onClick = { api?.let { onBrowse(src, it) } }) { Text("Choose single files…") }
                            Text("Or bring back everything of a kind:", style = MaterialTheme.typography.bodySmall)
                        }
                        for (c in Category.entries) {
                            val info = src.categories[c.key] ?: continue
                            val n = info.files + if (deleted) info.deletedFiles else 0
                            if (n == 0 && info.deletedFiles == 0) continue
                            Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                                Checkbox(checked = selected[c.key] == true, onCheckedChange = { selected[c.key] = it })
                                Text(c.label, Modifier.weight(1f))
                                Text("$n · ${formatBytes(info.bytes + if (deleted) info.deletedBytes else 0)}",
                                    style = MaterialTheme.typography.bodySmall)
                            }
                        }
                        val gone = src.categories.values.sumOf { it.deletedFiles }
                        if (gone > 0) Row(verticalAlignment = Alignment.CenterVertically) {
                            Column(Modifier.weight(1f)) {
                                Text("Also files deleted from the phone")
                                Text("$gone files (${formatBytes(src.categories.values.sumOf { it.deletedBytes })}) " +
                                    "that were deleted after they were backed up, e.g. to free up space",
                                    style = MaterialTheme.typography.bodySmall,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant)
                            }
                            Switch(checked = deleted, onCheckedChange = { on ->
                                deleted = on
                                // categories that only have deleted files follow the switch
                                for ((k, v) in src.categories) if (v.files == 0) selected[k] = on
                            })
                        }
                        if (selected[Category.VIDEOS.key] == true) {
                            Row(verticalAlignment = Alignment.CenterVertically) {
                                Column(Modifier.weight(1f)) {
                                    Text("Phone-sized videos")
                                    Text("Get the 1080p copies; the 4K originals stay on $serverName",
                                        style = MaterialTheme.typography.bodySmall,
                                        color = MaterialTheme.colorScheme.onSurfaceVariant)
                                }
                                Switch(checked = small, onCheckedChange = { small = it })
                            }
                        }
                        val need = src.categories.filterKeys { selected[it] == true }.values
                            .sumOf { it.bytes + if (deleted) it.deletedBytes else 0 } -
                            (if (small && selected[Category.VIDEOS.key] == true)
                                ((src.categories[Category.VIDEOS.key]?.bytes ?: 0) - src.smallVideoBytes).coerceAtLeast(0) else 0)
                        val free = Environment.getExternalStorageDirectory().usableSpace
                        Text("Needs up to ${formatBytes(need)} · ${formatBytes(free)} free on this phone",
                            style = MaterialTheme.typography.bodySmall,
                            color = if (need > free) MaterialTheme.colorScheme.error else MaterialTheme.colorScheme.onSurfaceVariant)
                        if (!Permissions.hasStorage(ctx)) Text("Allow “All files access” first (Permissions card) so " +
                            "photos and files can be put back.", color = MaterialTheme.colorScheme.error,
                            style = MaterialTheme.typography.bodySmall)
                        Text("Files that are already on this phone are skipped. Nothing on this phone is deleted.",
                            style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                    }
                }
            }
        },
        confirmButton = {
            val src = picked
            if (src != null) Button(enabled = selected.values.any { it }, onClick = {
                onStart(RestoreRequest(src.id, src.name, selected.filterValues { it }.keys.toSet(), small, deleted))
            }) { Text("Restore") }
        },
        dismissButton = {
            TextButton(onClick = { if (picked != null) picked = null else onDismiss() }) {
                Text(if (picked != null) "Back" else "Cancel")
            }
        },
    )
}
