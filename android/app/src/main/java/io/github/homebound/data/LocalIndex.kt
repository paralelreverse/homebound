package io.github.homebound.data

import android.content.ContentValues
import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper

/**
 * What this phone has already backed up, so each run only looks at new and
 * changed files.  The PC keeps its own authoritative index; if this database
 * is lost (reinstall) the PC recognises files by their SHA-256 and nothing is
 * transferred twice.
 */
class LocalIndex private constructor(context: Context) :
    SQLiteOpenHelper(context, "index.db", null, 1) {

    data class Entry(
        val path: String, val category: String, val size: Long, val mtime: Long,
        val sha256: String, val state: Int, val origSha256: String?,
    )

    companion object {
        const val STATE_HASHED = 0      // hash cached, not confirmed on the PC yet
        const val STATE_BACKED_UP = 1   // the PC has this exact file
        const val STATE_REPLACED = 2    // file was swapped for the PC's small copy; original is on the PC

        @Volatile private var instance: LocalIndex? = null
        fun get(context: Context) = instance ?: synchronized(this) {
            instance ?: LocalIndex(context.applicationContext).also { instance = it }
        }
    }

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """CREATE TABLE files (
                path TEXT PRIMARY KEY, category TEXT NOT NULL, size INTEGER NOT NULL, mtime INTEGER NOT NULL,
                sha256 TEXT NOT NULL, state INTEGER NOT NULL, orig_sha256 TEXT, updated INTEGER NOT NULL)"""
        )
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {}

    fun get(path: String): Entry? =
        readableDatabase.rawQuery(
            "SELECT path, category, size, mtime, sha256, state, orig_sha256 FROM files WHERE path=?", arrayOf(path)
        ).use { c ->
            if (!c.moveToFirst()) null
            else Entry(c.getString(0), c.getString(1), c.getLong(2), c.getLong(3), c.getString(4), c.getInt(5),
                if (c.isNull(6)) null else c.getString(6))
        }

    /** True if this exact file (same size and modification time) is already on the PC. */
    fun isBackedUp(path: String, size: Long, mtime: Long): Boolean {
        val e = get(path) ?: return false
        return e.state != STATE_HASHED && e.size == size && e.mtime == mtime
    }

    /** A previously computed hash for this exact file, so we don't hash big videos twice. */
    fun cachedHash(path: String, size: Long, mtime: Long): String? {
        val e = get(path) ?: return null
        return if (e.size == size && e.mtime == mtime) e.sha256 else null
    }

    fun put(path: String, category: String, size: Long, mtime: Long, sha256: String, state: Int, origSha: String? = null) {
        val v = ContentValues().apply {
            put("path", path); put("category", category); put("size", size); put("mtime", mtime)
            put("sha256", sha256); put("state", state); put("orig_sha256", origSha)
            put("updated", System.currentTimeMillis())
        }
        writableDatabase.insertWithOnConflict("files", null, v, SQLiteDatabase.CONFLICT_REPLACE)
    }

    /** The PC lost its copy of these files: offer them again at the next [isBackedUp] question. */
    fun markNotBackedUp(paths: List<String>) {
        val db = writableDatabase
        db.beginTransaction()
        try {
            for (p in paths) db.execSQL("UPDATE files SET state=$STATE_HASHED WHERE path=?", arrayOf(p))
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }
    }

    /** Paths we backed up earlier (in the given categories) that were not seen in this scan. */
    fun missingFrom(seen: Set<String>, categories: Set<String>): List<String> {
        if (categories.isEmpty()) return emptyList()
        val out = ArrayList<String>()
        val marks = categories.joinToString(",") { "?" }
        readableDatabase.rawQuery(
            "SELECT path FROM files WHERE state != 0 AND category IN ($marks) AND path NOT LIKE 'exports/%'",
            categories.toTypedArray()
        ).use { c -> while (c.moveToNext()) if (c.getString(0) !in seen) out.add(c.getString(0)) }
        return out
    }

    fun remove(paths: List<String>) {
        val db = writableDatabase
        db.beginTransaction()
        try {
            for (p in paths) db.delete("files", "path=?", arrayOf(p))
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }
    }

    fun count(): Long = readableDatabase.rawQuery("SELECT COUNT(*) FROM files WHERE state != 0", null)
        .use { if (it.moveToFirst()) it.getLong(0) else 0 }

    fun clear() {
        writableDatabase.delete("files", null, null)
    }
}
