package io.github.homebound.ui

import android.Manifest
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.provider.Settings as AndroidSettings
import android.text.format.DateUtils
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.FilterChip
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.work.WorkInfo
import androidx.work.WorkManager
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanOptions
import io.github.homebound.MainActivity
import io.github.homebound.backup.NewVersion
import io.github.homebound.backup.Warnings
import io.github.homebound.backup.formatBytes
import io.github.homebound.data.ActivityLog
import io.github.homebound.data.Category
import io.github.homebound.data.LocalIndex
import io.github.homebound.data.Settings
import io.github.homebound.link.Link
import io.github.homebound.net.Pairing
import io.github.homebound.net.PairingCode
import io.github.homebound.net.ServerApi
import io.github.homebound.restore.RestoreWorker
import io.github.homebound.trigger.Triggers
import io.github.homebound.util.Permissions
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

internal fun Context.tryStart(vararg intents: Intent) {
    for (i in intents) if (runCatching { startActivity(i) }.isSuccess) return
}

@Composable
fun MainScreen(activity: MainActivity) {
    val ctx = LocalContext.current
    val settings = remember { Settings(ctx) }
    val tick by activity.resumeTick
    var refresh by remember { mutableIntStateOf(0) }
    var paired by remember { mutableStateOf(settings.isPaired) }
    val scope = rememberCoroutineScope()

    val wm = remember { WorkManager.getInstance(ctx) }
    val nowInfos by wm.getWorkInfosForUniqueWorkFlow(Triggers.WORK_NOW).collectAsState(initial = emptyList())
    val periodicInfos by wm.getWorkInfosForUniqueWorkFlow(Triggers.WORK_PERIODIC).collectAsState(initial = emptyList())
    val running = (nowInfos + periodicInfos).firstOrNull { it.state == WorkInfo.State.RUNNING }
    val waiting = nowInfos.any { it.state == WorkInfo.State.ENQUEUED }

    var pairBusy by remember { mutableStateOf(false) }
    var pairError by remember { mutableStateOf<String?>(null) }
    fun pair(text: String) {
        val code = PairingCode.parse(text)
        if (code == null) {
            pairError = "That is not a Proto-link pairing code."
            return
        }
        pairBusy = true
        pairError = null
        scope.launch {
            val err = withContext(Dispatchers.IO) { Pairing.pair(ctx, code) }
            pairBusy = false
            if (err == null) {
                paired = true
                Triggers.setup(ctx)
                Link.check(ctx)
                if (Permissions.hasStorage(ctx)) Triggers.backupNow(ctx, manual = true)
            } else {
                pairError = err
            }
        }
    }

    val link by activity.pendingPairingLink
    LaunchedEffect(link) {
        link?.let {
            activity.pendingPairingLink.value = null
            if (!pairBusy) pair(it)
        }
    }

    var browsing by remember { mutableStateOf<Pair<Source, ServerApi>?>(null) }
    // A screen reader must not read what is behind the backup's files.
    Scaffold(if (browsing != null) Modifier.clearAndSetSemantics { } else Modifier) { padding ->
        LazyColumn(
            contentPadding = PaddingValues(
                start = 16.dp, end = 16.dp,
                top = padding.calculateTopPadding() + 16.dp, bottom = padding.calculateBottomPadding() + 24.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            item {
                Column {
                    Text("Proto-link", style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.Bold)
                    Text("The app that unites all of your devices.",
                        style = MaterialTheme.typography.bodyMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
                    Text("Alpha version: you use it at your own risk",
                        style = MaterialTheme.typography.labelLarge, color = MaterialTheme.colorScheme.error)
                }
            }
            if (!paired) {
                item { PairCard(pairBusy, pairError, ::pair) }
            } else {
                item { NewVersionCard(tick + refresh + if (running == null) 0 else 1) }
                item { StatusCard(settings, running, waiting, tick + refresh) }
                item { LinkCard(settings, tick + refresh) { refresh++ } }
                item { PermissionsCard(settings, tick + refresh) { refresh++ } }
                item { RestoreCard(settings.serverName, tick + refresh) { source, api -> browsing = source to api } }
                item { CategoriesCard(settings) }
                item { VideosCard(settings) }
                item { OptionsCard(settings) }
                item { ActivityCard(tick + refresh + (running?.progress?.getInt("done", 0) ?: 0) / 25 + nowInfos.size) }
                item {
                    UnpairButton {
                        settings.unpair()
                        Link.setup(ctx)
                        LocalIndex.get(ctx).clear()
                        Triggers.cancelAutomatic(ctx)
                        Warnings.setup(ctx)
                        Warnings.check(ctx)
                        paired = false
                    }
                }
            }
        }
    }
    browsing?.let { (source, api) ->
        BackupBrowser(settings.serverName, source, api, onDismiss = { browsing = null }) { req, files ->
            browsing = null
            RestoreWorker.startFiles(ctx, req, files)
            refresh++
        }
    }
}

@Composable
internal fun SectionCard(title: String, content: @Composable () -> Unit) {
    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Text(title, style = MaterialTheme.typography.titleMedium)
            content()
        }
    }
}

@Composable
internal fun SwitchRow(title: String, subtitle: String?, initial: Boolean, onChange: (Boolean) -> Unit) {
    var checked by remember { mutableStateOf(initial) }
    Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
        Column(Modifier.weight(1f)) {
            Text(title, style = MaterialTheme.typography.bodyLarge)
            if (subtitle != null) Text(subtitle, style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
        Spacer(Modifier.width(12.dp))
        Switch(checked = checked, onCheckedChange = { checked = it; onChange(it) })
    }
}

// --------------------------------------------------------------------- pairing

@Composable
private fun PairCard(busy: Boolean, error: String?, onCode: (String) -> Unit) {
    val scanner = rememberLauncherForActivityResult(ScanContract()) { result ->
        result.contents?.let(onCode)
    }
    var showPaste by remember { mutableStateOf(false) }
    SectionCard("Pair with your PC") {
        Text("1. Install Proto-link on your Linux PC and open it.\n" +
            "2. Click “Pair Phone” on the PC.\n" +
            "3. Connect this phone to the same Wi-Fi and scan the QR code.\n\n" +
            "New phone? After pairing you can restore your old phone's backup.")
        if (busy) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                CircularProgressIndicator(Modifier.padding(end = 12.dp))
                Text("Connecting to your PC…")
            }
        } else {
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Button(onClick = {
                    scanner.launch(ScanOptions()
                        .setDesiredBarcodeFormats(ScanOptions.QR_CODE)
                        .setPrompt("Scan the QR code shown by Proto-link on your PC")
                        .setBeepEnabled(false)
                        .setOrientationLocked(false))
                }) { Text("Scan QR code") }
                OutlinedButton(onClick = { showPaste = true }) { Text("Paste code") }
            }
        }
        if (error != null) Text(error, color = MaterialTheme.colorScheme.error)
    }
    if (showPaste) {
        var text by remember { mutableStateOf("") }
        AlertDialog(
            onDismissRequest = { showPaste = false },
            title = { Text("Pairing code") },
            text = {
                OutlinedTextField(value = text, onValueChange = { text = it }, minLines = 3,
                    label = { Text("homebound://pair?…") })
            },
            confirmButton = { TextButton(onClick = { showPaste = false; onCode(text) }) { Text("Pair") } },
            dismissButton = { TextButton(onClick = { showPaste = false }) { Text("Cancel") } },
        )
    }
}

// ---------------------------------------------------------------------- status

@Composable
private fun NewVersionCard(key: Int) {
    val ctx = LocalContext.current
    val version = remember(key) { NewVersion.available(ctx) } ?: return
    SectionCard("Proto-link $version is out") {
        Text("This phone has ${NewVersion.installed(ctx)}. Download the new APK and install it over this version: the pairing and " +
            "your settings stay. Update Proto-link on the PC as well.", style = MaterialTheme.typography.bodySmall)
        Button(onClick = { ctx.tryStart(NewVersion.page(version)) }) { Text("Open the download page") }
    }
}

@Composable
private fun StatusCard(settings: Settings, running: WorkInfo?, waiting: Boolean, tick: Int) {
    val ctx = LocalContext.current
    SectionCard("Paired with ${settings.serverName}") {
        val last = settings.lastBackup
        var now by remember { mutableStateOf(System.currentTimeMillis()) }
        LaunchedEffect(last) { while (true) { now = System.currentTimeMillis(); delay(30_000) } }
        Text("Last backup: " + if (last == 0L) "never"
            else DateUtils.getRelativeTimeSpanString(last, maxOf(now, last), DateUtils.MINUTE_IN_MILLIS).toString())
        if (settings.lastResult.isNotEmpty()) {
            Text(settings.lastResult, style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
        val warnings = remember(tick, now, running == null) { Warnings.current(ctx) }
        for (w in warnings) {
            Column {
                Text(w.title, color = MaterialTheme.colorScheme.error, fontWeight = FontWeight.Medium)
                Text(w.text, style = MaterialTheme.typography.bodySmall)
            }
        }
        if (running != null) {
            val p = running.progress
            val phase = p.getString("phase") ?: "Starting…"
            val detail = p.getString("detail") ?: ""
            val total = p.getInt("total", 0)
            val bytesTotal = p.getLong("bytesTotal", 0)
            val bytesDone = p.getLong("bytesDone", 0)
            HorizontalDivider()
            Text(phase, fontWeight = FontWeight.Medium)
            if (total > 0) Text("${p.getInt("done", 0)} of $total files · ${formatBytes(bytesDone)} of ${formatBytes(bytesTotal)}",
                style = MaterialTheme.typography.bodySmall)
            if (detail.isNotEmpty()) Text(detail, style = MaterialTheme.typography.bodySmall, maxLines = 1)
            if (bytesTotal > 0) LinearProgressIndicator(progress = { (bytesDone.toFloat() / bytesTotal).coerceIn(0f, 1f) },
                modifier = Modifier.fillMaxWidth())
            else LinearProgressIndicator(Modifier.fillMaxWidth())
            OutlinedButton(onClick = { WorkManager.getInstance(ctx).cancelWorkById(running.id) }) { Text("Stop") }
        } else {
            if (waiting) Text("Waiting for Wi-Fi…", style = MaterialTheme.typography.bodySmall)
            Button(onClick = { Triggers.backupNow(ctx, manual = true) }) { Text("Back up now") }
        }
    }
}

// ----------------------------------------------------------------- permissions

private data class Perm(val title: String, val why: String, val granted: Boolean, val grant: () -> Unit)

@Composable
private fun PermissionsCard(settings: Settings, @Suppress("UNUSED_PARAMETER") tick: Int, onChanged: () -> Unit) {
    val ctx = LocalContext.current
    val request = rememberLauncherForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) { onChanged() }
    fun runtime(p: String) = Permissions.granted(ctx, p)
    val perms = buildList {
        add(Perm("All files access", "Read photos, videos, music and documents, and swap in small video copies",
            Permissions.hasStorage(ctx)) {
            if (Build.VERSION.SDK_INT >= 30) ctx.tryStart(Permissions.storageSettingsIntent(ctx),
                Intent(AndroidSettings.ACTION_MANAGE_ALL_FILES_ACCESS_PERMISSION))
            else request.launch(Permissions.legacyStoragePermissions())
        })
        if (settings.isEnabled(Category.MESSAGES)) add(Perm("SMS & MMS", "Back up your messages",
            runtime(Manifest.permission.READ_SMS)) { request.launch(arrayOf(Manifest.permission.READ_SMS)) })
        if (settings.isEnabled(Category.CALLS)) add(Perm("Call log", "Back up your call history",
            runtime(Manifest.permission.READ_CALL_LOG)) { request.launch(arrayOf(Manifest.permission.READ_CALL_LOG)) })
        if (settings.isEnabled(Category.CONTACTS)) add(Perm("Contacts", "Back up your contacts",
            runtime(Manifest.permission.READ_CONTACTS)) { request.launch(arrayOf(Manifest.permission.READ_CONTACTS)) })
        if (settings.isEnabled(Category.CALENDAR)) add(Perm("Calendar", "Back up your calendar events",
            runtime(Manifest.permission.READ_CALENDAR)) { request.launch(arrayOf(Manifest.permission.READ_CALENDAR)) })
        if (Build.VERSION.SDK_INT >= 33) add(Perm("Notifications", "Show progress, and warn you when backups stop",
            runtime(Manifest.permission.POST_NOTIFICATIONS)) { request.launch(arrayOf(Manifest.permission.POST_NOTIFICATIONS)) })
        add(Perm("Unrestricted battery", "Lets backups start by themselves when you get home",
            Permissions.ignoresBatteryOptimizations(ctx)) {
            ctx.tryStart(Permissions.batteryIntent(ctx), Intent(AndroidSettings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
        })
    }
    val missing = perms.filter { !it.granted }
    if (missing.isEmpty()) return
    SectionCard("Permissions needed") {
        for (p in missing) {
            Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                Column(Modifier.weight(1f)) {
                    Text(p.title, style = MaterialTheme.typography.bodyLarge)
                    Text(p.why, style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                }
                TextButton(onClick = p.grant) { Text("Allow") }
            }
        }
        TextButton(onClick = {
            ctx.tryStart(Intent(AndroidSettings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:${ctx.packageName}")))
        }) { Text("Open app settings") }
    }
}

// ---------------------------------------------------------------------- choices

@Composable
private fun CategoriesCard(settings: Settings) {
    SectionCard("What to back up") {
        for (c in Category.entries) {
            SwitchRow(c.label, if (c == Category.APPS) "Installable copies of apps you installed (not their data)" else null,
                settings.isEnabled(c)) { settings.setEnabled(c, it) }
        }
    }
}

@Composable
private fun VideosCard(settings: Settings) {
    var days by remember { mutableIntStateOf(settings.replaceAfterDays) }
    SectionCard("Large videos") {
        SwitchRow("Keep 4K originals only on the PC",
            "After a large video is safely backed up, the PC makes a 1080p copy that replaces it on this phone",
            settings.replaceVideos) { settings.replaceVideos = it }
        Text("Swap in the small copy", style = MaterialTheme.typography.bodyMedium)
        Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
            for ((value, label) in listOf(0 to "Right away", 1 to "After a day", 7 to "After a week", 30 to "After a month")) {
                FilterChip(selected = days == value, onClick = { days = value; settings.replaceAfterDays = value },
                    label = { Text(label) })
            }
        }
    }
}

@Composable
private fun OptionsCard(settings: Settings) {
    val ctx = LocalContext.current
    SectionCard("Options") {
        SwitchRow("Back up automatically", "When this phone joins the Wi-Fi network your PC is on", settings.autoBackup) {
            settings.autoBackup = it
            if (it) Triggers.setup(ctx) else Triggers.cancelAutomatic(ctx)
        }
        SwitchRow("Warn me when backups stop",
            (if (settings.warnAfterDays > 0) "After ${settings.warnAfterDays} days without one (set on the PC), or when "
            else "When ") + "the PC's backup drives have a problem", settings.warnings) {
            settings.warnings = it
            Warnings.check(ctx)
        }
        SwitchRow("Only while charging", null, settings.onlyWhileCharging) {
            settings.onlyWhileCharging = it
            Triggers.setup(ctx)
        }
        SwitchRow("Include hidden files and folders", "Names starting with a dot, e.g. app caches", settings.includeHidden) {
            settings.includeHidden = it
        }
        Text("${LocalIndex.get(ctx).count()} files backed up so far", style = MaterialTheme.typography.bodySmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant)
    }
}

@Composable
private fun ActivityCard(key: Int) {
    val ctx = LocalContext.current
    val lines = remember(key) { ActivityLog.recent(ctx, 30) }
    if (lines.isEmpty()) return
    SectionCard("Recent activity") {
        for (l in lines) Text(l, style = MaterialTheme.typography.bodySmall)
    }
}

@Composable
private fun UnpairButton(onConfirm: () -> Unit) {
    var ask by remember { mutableStateOf(false) }
    Spacer(Modifier.height(4.dp))
    TextButton(onClick = { ask = true }) { Text("Unpair from this PC", color = MaterialTheme.colorScheme.error) }
    if (ask) AlertDialog(
        onDismissRequest = { ask = false },
        title = { Text("Unpair?") },
        text = { Text("Backups stop until you pair again. Everything already backed up stays on the PC, and continues from there when you pair again.") },
        confirmButton = { TextButton(onClick = { ask = false; onConfirm() }) { Text("Unpair") } },
        dismissButton = { TextButton(onClick = { ask = false }) { Text("Cancel") } },
    )
}
