package io.github.homebound.link

import android.Manifest
import android.annotation.SuppressLint
import android.bluetooth.BluetoothClass
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothManager
import android.bluetooth.BluetoothProfile
import android.content.Context
import android.os.Build
import io.github.homebound.util.Permissions
import org.json.JSONArray
import org.json.JSONObject

/** Headphones, watches and other things connected to this phone by Bluetooth, for the PC's device list. */
@SuppressLint("MissingPermission")  // checked in allowed()
object Bluetooth {
    /** Sent when the battery of a connected device changes. Android has no public name for it. */
    const val BATTERY_CHANGED = "android.bluetooth.device.action.BATTERY_LEVEL_CHANGED"

    fun permissions(): List<String> =
        if (Build.VERSION.SDK_INT >= 31) listOf(Manifest.permission.BLUETOOTH_CONNECT) else emptyList()

    fun allowed(ctx: Context) = permissions().all { Permissions.granted(ctx, it) }

    fun connected(ctx: Context): JSONArray {
        val list = JSONArray()
        val manager = ctx.getSystemService(BluetoothManager::class.java)
        val adapter = manager?.adapter ?: return list
        if (!allowed(ctx) || !adapter.isEnabled) return list
        val lowEnergy = runCatching { manager.getConnectedDevices(BluetoothProfile.GATT) }.getOrDefault(emptyList())
        for (d in (adapter.bondedDevices.orEmpty() + lowEnergy).distinctBy { it.address }) {
            if (d !in lowEnergy && !isConnected(d)) continue
            val name = (if (Build.VERSION.SDK_INT >= 30) d.alias else null) ?: d.name ?: continue
            val o = JSONObject().put("name", name).put("kind", kind(d.bluetoothClass))
            battery(d)?.let { o.put("battery", it) }
            list.put(o)
        }
        return list
    }

    // Both methods are in every Android version, but not in the public list of functions. If one is missing,
    // the device is simply not shown, or shown without its battery.
    private fun isConnected(d: BluetoothDevice) =
        runCatching { BluetoothDevice::class.java.getMethod("isConnected").invoke(d) as Boolean }.getOrDefault(false)

    private fun battery(d: BluetoothDevice): Int? =
        runCatching { BluetoothDevice::class.java.getMethod("getBatteryLevel").invoke(d) as Int }.getOrNull()?.takeIf { it in 0..100 }

    /** One of the words in docs/PROTOCOL.md, or "" when the device doesn't say what it is. */
    internal fun kind(c: BluetoothClass?): String = when (c?.deviceClass) {
        BluetoothClass.Device.AUDIO_VIDEO_HEADPHONES -> "headphones"
        BluetoothClass.Device.AUDIO_VIDEO_WEARABLE_HEADSET, BluetoothClass.Device.AUDIO_VIDEO_HANDSFREE -> "headset"
        BluetoothClass.Device.AUDIO_VIDEO_LOUDSPEAKER, BluetoothClass.Device.AUDIO_VIDEO_PORTABLE_AUDIO,
        BluetoothClass.Device.AUDIO_VIDEO_HIFI_AUDIO, BluetoothClass.Device.AUDIO_VIDEO_CAR_AUDIO -> "speaker"
        BluetoothClass.Device.WEARABLE_GLASSES -> "glasses"
        else -> when (c?.majorDeviceClass) {
            BluetoothClass.Device.Major.WEARABLE -> "watch"
            BluetoothClass.Device.Major.COMPUTER -> "computer"
            BluetoothClass.Device.Major.PERIPHERAL -> peripheral(c.deviceClass)
            else -> ""
        }
    }

    /** Bits 6 and 7 of the class say keyboard and mouse, bits 2 to 5 what else it is. */
    private fun peripheral(c: Int) = when {
        c and 0x3C == 0x04 || c and 0x3C == 0x08 -> "gamepad"
        c and 0x40 != 0 -> "keyboard"
        c and 0x80 != 0 -> "mouse"
        else -> ""
    }
}
