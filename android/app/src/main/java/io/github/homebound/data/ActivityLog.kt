package io.github.homebound.data

import android.content.Context
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/** Small rolling log shown in the app ("Recent activity"). */
object ActivityLog {
    private const val MAX_LINES = 200
    private val fmt = SimpleDateFormat("dd MMM HH:mm", Locale.getDefault())

    private fun file(ctx: Context) = File(ctx.filesDir, "activity.log")

    @Synchronized
    fun add(ctx: Context, message: String) {
        val f = file(ctx)
        val lines = if (f.exists()) f.readLines().takeLast(MAX_LINES - 1) else emptyList()
        f.writeText((lines + "${fmt.format(Date())}  ${message.replace('\n', ' ')}").joinToString("\n"))
    }

    @Synchronized
    fun recent(ctx: Context, n: Int = 40): List<String> {
        val f = file(ctx)
        return if (f.exists()) f.readLines().takeLast(n).reversed() else emptyList()
    }
}
