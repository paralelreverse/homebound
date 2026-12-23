package io.github.homebound.restore

import android.app.Activity
import android.app.Service
import android.app.role.RoleManager
import android.content.BroadcastReceiver
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.Bundle
import android.os.IBinder
import android.provider.Settings
import android.provider.Telephony
import android.widget.Toast

/**
 * Only the default SMS app may write messages.  To restore them Mobile Link briefly becomes the
 * default SMS app (Android requires these components for that), then hands the role back.
 */
object SmsRole {
    /** getDefaultSmsPackage() returns null on some Android versions, so ask the role manager where there is one. */
    fun isDefault(ctx: Context): Boolean =
        if (Build.VERSION.SDK_INT >= 29) ctx.getSystemService(RoleManager::class.java).isRoleHeld(RoleManager.ROLE_SMS)
        else Telephony.Sms.getDefaultSmsPackage(ctx) == ctx.packageName

    /** The current messaging app, so it can be made the default again afterwards. */
    private fun currentSmsApp(ctx: Context): String? {
        Telephony.Sms.getDefaultSmsPackage(ctx)?.takeIf { it != ctx.packageName }?.let { return it }
        val pm = ctx.packageManager
        val sendTo = Intent(Intent.ACTION_SENDTO, android.net.Uri.parse("smsto:"))
        pm.resolveActivity(sendTo, android.content.pm.PackageManager.MATCH_DEFAULT_ONLY)?.activityInfo?.packageName
            ?.takeIf { it != ctx.packageName && it != "android" }?.let { return it }
        return pm.queryIntentActivities(sendTo, 0).map { it.activityInfo.packageName }
            .firstOrNull { it != ctx.packageName }
    }

    /** Intent that asks the user to make Mobile Link the default SMS app. */
    fun requestIntent(ctx: Context): Intent {
        if (!isDefault(ctx)) RestoreState(ctx).previousSmsApp = currentSmsApp(ctx) ?: ""
        return if (Build.VERSION.SDK_INT >= 29) {
            ctx.getSystemService(RoleManager::class.java).createRequestRoleIntent(RoleManager.ROLE_SMS)
        } else {
            @Suppress("DEPRECATION")
            Intent(Telephony.Sms.Intents.ACTION_CHANGE_DEFAULT).putExtra(Telephony.Sms.Intents.EXTRA_PACKAGE_NAME, ctx.packageName)
        }
    }

    /** Intents to give the role back to the previous messaging app (best one first). */
    fun giveBackIntents(ctx: Context): List<Intent> {
        val prev = RestoreState(ctx).previousSmsApp.takeIf { it.isNotEmpty() && it != ctx.packageName }
        val out = ArrayList<Intent>()
        if (Build.VERSION.SDK_INT < 29 && prev != null) {
            @Suppress("DEPRECATION")
            out += Intent(Telephony.Sms.Intents.ACTION_CHANGE_DEFAULT).putExtra(Telephony.Sms.Intents.EXTRA_PACKAGE_NAME, prev)
        }
        // Messaging apps ask to become the default again when opened
        prev?.let { ctx.packageManager.getLaunchIntentForPackage(it) }?.let { out += it }
        out += Intent(Settings.ACTION_MANAGE_DEFAULT_APPS_SETTINGS)
        return out
    }
}

/** Stores SMS that arrive while Mobile Link is (briefly) the default SMS app, so none are lost. */
class SmsDeliverReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != Telephony.Sms.Intents.SMS_DELIVER_ACTION) return
        val parts = Telephony.Sms.Intents.getMessagesFromIntent(intent) ?: return
        if (parts.isEmpty()) return
        val v = ContentValues().apply {
            put("address", parts[0].displayOriginatingAddress)
            put("body", parts.joinToString("") { it.displayMessageBody ?: "" })
            put("date", System.currentTimeMillis())
            put("date_sent", parts[0].timestampMillis)
            put("read", 0)
            put("seen", 0)
            put("type", Telephony.Sms.MESSAGE_TYPE_INBOX)
        }
        context.contentResolver.insert(Telephony.Sms.Inbox.CONTENT_URI, v)
    }
}

/** Required for the SMS role.  MMS can't be downloaded here; the messaging app fetches it later. */
class MmsDeliverReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {}
}

/** Required for the SMS role ("quick reply" from the call screen). */
class RespondViaMessageService : Service() {
    override fun onBind(intent: Intent?): IBinder? = null
    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        stopSelf(startId)
        return START_NOT_STICKY
    }
}

/** Required for the SMS role ("send a message to…").  Points the user back to their messaging app. */
class ComposeRedirectActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        Toast.makeText(this, "Mobile Link can't send messages. Switch your default messaging app back " +
            "(Settings › Apps › Default apps › SMS app).", Toast.LENGTH_LONG).show()
        for (i in SmsRole.giveBackIntents(this)) if (runCatching { startActivity(i) }.isSuccess) break
        finish()
    }
}
