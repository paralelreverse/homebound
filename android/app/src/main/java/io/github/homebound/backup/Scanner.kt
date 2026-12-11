package io.github.homebound.backup

import android.content.Context
import android.os.Build
import android.os.Environment
import android.os.storage.StorageManager
import io.github.homebound.data.Category
import java.io.File

/** One thing to back up.  [path] is how the PC knows it, e.g. "primary/DCIM/Camera/IMG_1.jpg". */
data class Item(val path: String, val file: File, val category: Category, val size: Long, val mtime: Long)

data class Volume(val id: String, val root: File)

object Volumes {
    /** Internal shared storage ("primary") and SD cards ("sd-<uuid>"). */
    fun list(ctx: Context): List<Volume> {
        val out = mutableListOf(Volume("primary", Environment.getExternalStorageDirectory()))
        if (Build.VERSION.SDK_INT >= 30) {
            val sm = ctx.getSystemService(StorageManager::class.java)
            for (v in sm.storageVolumes) {
                if (v.isPrimary || v.state != Environment.MEDIA_MOUNTED) continue
                val dir = v.directory ?: continue
                out += Volume("sd-" + (v.uuid ?: dir.name), dir)
            }
        } else {
            ctx.getExternalFilesDirs(null).drop(1).filterNotNull().forEach { f ->
                val root = File(f.path.substringBefore("/Android/data"))
                out += Volume("sd-" + root.name, root)
            }
        }
        return out
    }

    fun fileFor(ctx: Context, phonePath: String): File? {
        val id = phonePath.substringBefore('/')
        val rest = phonePath.substringAfter('/', "")
        val vol = list(ctx).firstOrNull { it.id == id } ?: return null
        return File(vol.root, rest)
    }
}

object Scanner {
    private val PHOTO = setOf("jpg", "jpeg", "png", "heic", "heif", "webp", "gif", "dng", "raw", "bmp", "avif", "tif", "tiff")
    private val VIDEO = setOf("mp4", "mov", "mkv", "webm", "3gp", "m4v", "avi", "ts", "mts", "m2ts", "wmv")
    private val AUDIO = setOf("mp3", "m4a", "aac", "flac", "ogg", "oga", "opus", "wav", "amr", "wma", "mid", "midi", "3ga", "awb")

    fun categoryOf(name: String): Category = when (name.substringAfterLast('.', "").lowercase()) {
        in PHOTO -> Category.PHOTOS
        in VIDEO -> Category.VIDEOS
        in AUDIO -> Category.MUSIC
        else -> Category.FILES
    }

    /** Folders that are never backed up. */
    private fun skipDir(rel: String, name: String, includeHidden: Boolean): Boolean {
        if (rel == "Android/data" || rel == "Android/obb") return true // other apps' private data (not readable)
        if (name == ".thumbnails" || name == ".Trash" || name.startsWith(".trashed") || name == "LOST.DIR") return true
        return !includeHidden && name.startsWith(".")
    }

    private fun skipFile(name: String, includeHidden: Boolean): Boolean {
        if (name.startsWith(".trashed-") || name.startsWith(".pending-") || name.endsWith(".homebound-part")) return true
        return !includeHidden && name.startsWith(".")
    }

    /** Walk all volumes and return the files in the enabled categories, newest first per category. */
    fun scan(ctx: Context, enabled: Set<Category>, includeHidden: Boolean, cancelled: () -> Boolean): List<Item> {
        val fileCats = enabled.intersect(setOf(Category.PHOTOS, Category.VIDEOS, Category.MUSIC, Category.FILES))
        if (fileCats.isEmpty()) return emptyList()
        val items = ArrayList<Item>()
        for (vol in Volumes.list(ctx)) {
            if (!vol.root.canRead()) continue
            val stack = ArrayDeque<Pair<File, String>>()
            stack.add(vol.root to "")
            while (stack.isNotEmpty()) {
                if (cancelled()) return items
                val (dir, rel) = stack.removeLast()
                val children = dir.listFiles() ?: continue
                for (f in children) {
                    val childRel = if (rel.isEmpty()) f.name else "$rel/${f.name}"
                    if (f.isDirectory) {
                        if (!skipDir(childRel, f.name, includeHidden)) stack.add(f to childRel)
                    } else if (f.isFile && !skipFile(f.name, includeHidden)) {
                        val cat = categoryOf(f.name)
                        if (cat in fileCats) items += Item("${vol.id}/$childRel", f, cat, f.length(), f.lastModified())
                    }
                }
            }
        }
        // Small things first so a short visit home still backs up most files; newest first inside a category.
        val order = listOf(Category.PHOTOS, Category.MUSIC, Category.FILES, Category.VIDEOS)
        return items.sortedWith(compareBy<Item> { order.indexOf(it.category) }.thenByDescending { it.mtime })
    }
}
