package io.github.homebound.link

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.ImageDecoder
import android.graphics.Matrix
import android.media.ExifInterface
import android.os.Build
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.nio.ByteBuffer
import kotlin.math.max

/** Makes pictures small enough for the PC's window or for a picture message. */
object Pictures {
    private const val LARGEST = 1600

    /** The picture the right way up, its longer side at most [size] pixels. */
    fun decode(bytes: ByteArray, size: Int): Bitmap = try {
        if (Build.VERSION.SDK_INT >= 28) {
            ImageDecoder.decodeBitmap(ImageDecoder.createSource(ByteBuffer.wrap(bytes))) { d, info, _ ->
                d.allocator = ImageDecoder.ALLOCATOR_SOFTWARE
                val (w, h) = info.size.width to info.size.height
                if (max(w, h) > size) d.setTargetSize(max(1, (w.toLong() * size / max(w, h)).toInt()), max(1, (h.toLong() * size / max(w, h)).toInt()))
            }
        } else {
            val o = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            BitmapFactory.decodeByteArray(bytes, 0, bytes.size, o)
            var sample = 1
            while (max(o.outWidth, o.outHeight) / (sample * 2) >= size) sample *= 2
            val b = BitmapFactory.decodeByteArray(bytes, 0, bytes.size, BitmapFactory.Options().apply { inSampleSize = sample })!!
            val turn = when (runCatching { ExifInterface(bytes.inputStream()).getAttributeInt(ExifInterface.TAG_ORIENTATION, 1) }.getOrDefault(1)) {
                3 -> 180f; 6 -> 90f; 8 -> 270f; else -> 0f
            }
            val scale = (size.toFloat() / max(b.width, b.height)).coerceAtMost(1f)
            Bitmap.createBitmap(b, 0, 0, b.width, b.height, Matrix().apply { postScale(scale, scale); postRotate(turn) }, true)
        }
    } catch (e: Exception) {
        throw IOException("The phone can't open this kind of picture.")
    }

    fun jpeg(picture: Bitmap, quality: Int): ByteArray {
        // JPEG has no transparency; without this, it would turn black.
        val solid = if (!picture.hasAlpha()) picture else Bitmap.createBitmap(picture.width, picture.height, Bitmap.Config.ARGB_8888)
            .also { Canvas(it).apply { drawColor(Color.WHITE); drawBitmap(picture, 0f, 0f, null) } }
        return ByteArrayOutputStream().also { solid.compress(Bitmap.CompressFormat.JPEG, quality, it) }.toByteArray()
    }

    fun isGif(bytes: ByteArray) = bytes.size > 6 && String(bytes, 0, 4, Charsets.ISO_8859_1) == "GIF8"

    /**
     * The picture as it goes into a message of at most [limit] bytes. A new JPEG doesn't carry over where and with
     * what the photo was taken. A small GIF stays as it is, because it may move.
     */
    fun forMessage(bytes: ByteArray, limit: Int): ByteArray {
        if (isGif(bytes) && bytes.size <= limit) return bytes
        val full = decode(bytes, LARGEST)
        for (side in intArrayOf(LARGEST, 1280, 1024, 800, 640, 480, 320)) {
            val now = max(full.width, full.height)
            if (side > now && side != LARGEST) continue
            val b = if (side >= now) full else Bitmap.createScaledBitmap(full, max(1, full.width * side / now), max(1, full.height * side / now), true)
            for (quality in intArrayOf(88, 75, 60)) jpeg(b, quality).let { if (it.size <= limit) return it }
        }
        throw IOException("This picture can't be made small enough for a message.")
    }
}
