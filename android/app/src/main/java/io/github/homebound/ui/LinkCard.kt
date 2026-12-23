package io.github.homebound.ui

import android.content.ComponentName
import android.content.Intent
import android.os.Build
import android.provider.Settings as AndroidSettings
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import io.github.homebound.data.Settings
import io.github.homebound.link.ClipboardActivity
import io.github.homebound.link.Link
import io.github.homebound.link.LinkFeature
import io.github.homebound.link.LinkPermissions
import io.github.homebound.link.NotificationMirror
import io.github.homebound.link.Sender
import io.github.homebound.util.Permissions

/** The live connection: whether it's up, what it shares, and what still needs permission. */
@Composable
internal fun LinkCard(settings: Settings, tick: Int, onChanged: () -> Unit) {
    val ctx = LocalContext.current
    val state by Link.state.collectAsState()
    var on by remember { mutableStateOf(settings.linkOn) }
    val request = rememberLauncherForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) { onChanged() }
    val pick = rememberLauncherForActivityResult(ActivityResultContracts.GetMultipleContents()) { Sender.send(ctx, it) }

    fun allow(f: LinkFeature) {
        val missing = LinkPermissions.missing(ctx, f)
        when {
            "listener" in missing -> {
                val me = ComponentName(ctx, NotificationMirror::class.java).flattenToString()
                val list = Intent(AndroidSettings.ACTION_NOTIFICATION_LISTENER_SETTINGS)
                if (Build.VERSION.SDK_INT >= 30) ctx.tryStart(Intent(AndroidSettings.ACTION_NOTIFICATION_LISTENER_DETAIL_SETTINGS)
                    .putExtra(AndroidSettings.EXTRA_NOTIFICATION_LISTENER_COMPONENT_NAME, me), list)
                else ctx.tryStart(list)
            }
            "storage" in missing -> if (Build.VERSION.SDK_INT >= 30) ctx.tryStart(Permissions.storageSettingsIntent(ctx),
                Intent(AndroidSettings.ACTION_MANAGE_ALL_FILES_ACCESS_PERMISSION))
                else request.launch(Permissions.legacyStoragePermissions())
            missing.isNotEmpty() -> request.launch(missing.toTypedArray())
        }
    }

    SectionCard("Phone link") {
        SwitchRow("Stay connected at home", when {
            !on -> "Use this phone from your PC while both are on the same Wi-Fi"
            state == Link.State.CONNECTED -> "Connected to ${settings.serverName}"
            state == Link.State.LOOKING -> "Looking for ${settings.serverName}…"
            else -> "Not connected. Open Mobile Link on the PC."
        }, on) {
            on = it
            settings.linkOn = it
            io.github.homebound.trigger.Triggers.setup(ctx)
            if (it) Link.check(ctx)
        }
        if (!on) return@SectionCard
        if (state == Link.State.CONNECTED) Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            OutlinedButton(onClick = { pick.launch("*/*") }) { Text("Send files") }
            OutlinedButton(onClick = { ctx.startActivity(Intent(ctx, ClipboardActivity::class.java)) }) { Text("Send clipboard") }
        }
        HorizontalDivider()
        for (f in LinkFeature.entries) {
            var enabled by remember { mutableStateOf(settings.linkEnabled(f)) }
            SwitchRow(f.label, f.about, enabled) {
                enabled = it
                settings.setLinkEnabled(f, it)
                Link.changed(ctx)
            }
            val missing = remember(tick, enabled) { enabled && LinkPermissions.missing(ctx, f).isNotEmpty() }
            if (missing) Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                Column(Modifier.weight(1f)) {
                    Text("Needs your permission", style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.error)
                }
                TextButton(onClick = { allow(f) }) { Text("Allow") }
            }
        }
    }
}
