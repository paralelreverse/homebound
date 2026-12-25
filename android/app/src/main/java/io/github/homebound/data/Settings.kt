package io.github.homebound.data

import android.content.Context
import android.content.SharedPreferences
import androidx.core.content.edit
import io.github.homebound.link.LinkFeature

/** Backup categories. Keys match the PC side. */
enum class Category(val key: String, val label: String, val defaultOn: Boolean) {
    PHOTOS("photos", "Photos", true),
    VIDEOS("videos", "Videos", true),
    MUSIC("music", "Music & audio", true),
    FILES("files", "Documents & other files", true),
    MESSAGES("messages", "SMS & MMS", true),
    CALLS("calls", "Call log", true),
    CONTACTS("contacts", "Contacts", true),
    CALENDAR("calendar", "Calendar", true),
    APPS("apps", "Apps (APK files)", false);

    companion object {
        fun of(key: String) = entries.firstOrNull { it.key == key }
    }
}

/** Pairing data and user preferences. */
class Settings(context: Context) {
    private val p: SharedPreferences = context.getSharedPreferences("homebound", Context.MODE_PRIVATE)

    // ---------------------------------------------------------------- pairing
    val isPaired get() = deviceId.isNotEmpty() && deviceKey.isNotEmpty() && fingerprint.isNotEmpty()
    val serverId: String get() = p.getString("server_id", "")!!
    val serverName: String get() = p.getString("server_name", "")!!
    val fingerprint: String get() = p.getString("fingerprint", "")!!
    val deviceId: String get() = p.getString("device_id", "")!!
    val deviceKey: String get() = p.getString("device_key", "")!!
    val pairedHosts: List<String> get() = p.getString("hosts", "")!!.split(',').filter { it.isNotBlank() }
    val port: Int get() = p.getInt("port", 47800)
    val discoveryPort: Int get() = p.getInt("discovery_port", 47801)
    var lastHost: String
        get() = p.getString("last_host", "")!!
        set(v) = p.edit { putString("last_host", v) }

    fun savePairing(
        serverId: String, serverName: String, fingerprint: String, deviceId: String, deviceKey: String,
        hosts: List<String>, port: Int, discoveryPort: Int, host: String,
    ) = p.edit {
        putString("server_id", serverId); putString("server_name", serverName)
        putString("fingerprint", fingerprint.lowercase()); putString("device_id", deviceId)
        putString("device_key", deviceKey); putString("hosts", hosts.joinToString(","))
        putInt("port", port); putInt("discovery_port", discoveryPort); putString("last_host", host)
        putLong("paired_at", System.currentTimeMillis())
    }

    fun unpair() = p.edit {
        listOf("server_id", "server_name", "fingerprint", "device_id", "device_key", "hosts", "last_host",
            "last_backup", "last_result", "last_error_at", "paired_at", "pc_warnings", "warnings_told", "compare_with_pc").forEach { remove(it) }
    }

    /** The user accepted the alpha notice; nothing is shown before that. */
    var alphaAccepted: Boolean
        get() = p.getBoolean("alpha_accepted", false)
        set(v) = p.edit { putBoolean("alpha_accepted", v) }

    // ------------------------------------------------------------ preferences
    fun isEnabled(c: Category) = p.getBoolean("cat_${c.key}", c.defaultOn)
    fun setEnabled(c: Category, on: Boolean) = p.edit { putBoolean("cat_${c.key}", on) }

    var autoBackup: Boolean
        get() = p.getBoolean("auto_backup", true)
        set(v) = p.edit { putBoolean("auto_backup", v) }
    var onlyWhileCharging: Boolean
        get() = p.getBoolean("only_charging", false)
        set(v) = p.edit { putBoolean("only_charging", v) }
    var replaceVideos: Boolean
        get() = p.getBoolean("replace_videos", true)
        set(v) = p.edit { putBoolean("replace_videos", v) }
    /** Keep full-quality originals on the phone for this many days before swapping in the small copy. */
    var replaceAfterDays: Int
        get() = p.getInt("replace_after_days", 0)
        set(v) = p.edit { putInt("replace_after_days", v) }
    var includeHidden: Boolean
        get() = p.getBoolean("include_hidden", false)
        set(v) = p.edit { putBoolean("include_hidden", v) }

    /** Notifications when backups stop; the PC says after how many days (0 = never). */
    var warnings: Boolean
        get() = p.getBoolean("warnings", true)
        set(v) = p.edit { putBoolean("warnings", v) }
    var warnAfterDays: Int
        get() = p.getInt("warn_after_days", 7)
        set(v) = p.edit { putInt("warn_after_days", v) }

    // -------------------------------------------------------------- phone link
    var linkOn: Boolean
        get() = p.getBoolean("link", true)
        set(v) = p.edit { putBoolean("link", v) }
    val linkActive get() = isPaired && alphaAccepted && linkOn
    /** Something wants to know when the phone joins a Wi-Fi network. */
    val wantsWifi get() = linkActive || (isPaired && autoBackup)
    fun linkEnabled(f: LinkFeature) = p.getBoolean("link_${f.key}", true)
    fun setLinkEnabled(f: LinkFeature, on: Boolean) = p.edit { putBoolean("link_${f.key}", on) }

    // ------------------------------------------------------------------ state
    /** Id of the Wi-Fi connection the trigger last saw; a different id means the phone (re)joined Wi-Fi. */
    var lastWifiNetwork: String
        get() = p.getString("last_wifi_network", "")!!
        set(v) = p.edit { putString("last_wifi_network", v) }
    var lastBackup: Long
        get() = p.getLong("last_backup", 0)
        set(v) = p.edit { putLong("last_backup", v) }
    var lastResult: String
        get() = p.getString("last_result", "")!!
        set(v) = p.edit { putString("last_result", v) }
    var lastErrorAt: Long
        get() = p.getLong("last_error_at", 0)
        set(v) = p.edit { putLong("last_error_at", v) }
    /** An earlier backup continues, and this app doesn't know what was in it (see BackupEngine.compareWithPc). */
    var compareWithPc: Boolean
        get() = p.getBoolean("compare_with_pc", false)
        set(v) = p.edit { putBoolean("compare_with_pc", v) }
    var pairedAt: Long
        get() = p.getLong("paired_at", 0)
        set(v) = p.edit { putLong("paired_at", v) }
    /** Problems the PC reported at the last backup, as JSON (see Warnings). */
    var pcWarnings: String
        get() = p.getString("pc_warnings", "[]")!!
        set(v) = p.edit { putString("pc_warnings", v) }
    /** Which warnings the user was told about, and when. */
    var warningsTold: String
        get() = p.getString("warnings_told", "{}")!!
        set(v) = p.edit { putString("warnings_told", v) }
    /** The newest version the PC knows of, and the one the user was told about (see NewVersion). */
    var latestVersion: String
        get() = p.getString("latest_version", "")!!
        set(v) = p.edit { putString("latest_version", v) }
    var versionTold: String
        get() = p.getString("version_told", "")!!
        set(v) = p.edit { putString("version_told", v) }
    var lastAttempt: Long
        get() = p.getLong("last_attempt", 0)
        set(v) = p.edit { putLong("last_attempt", v) }
}
