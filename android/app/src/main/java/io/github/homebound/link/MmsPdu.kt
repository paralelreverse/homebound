package io.github.homebound.link

import java.io.ByteArrayOutputStream

/**
 * Builds a picture message in the form the mobile network expects ("M-Send.req", OMA MMS Encapsulation 1.2, in the binary
 * encoding of WAP WSP). Android sends such a message for any app, but has no public way to build one.
 */
object MmsPdu {
    private class Out : ByteArrayOutputStream() {
        fun raw(vararg bytes: Int) = bytes.forEach { write(it) }

        fun text(s: String) {
            val b = s.toByteArray()
            if (b.isNotEmpty() && b[0] < 0) write(0x7F)
            write(b, 0, b.size)
            write(0)
        }

        /** Seven bits per byte; the highest bit says that more follow. */
        fun uintvar(n: Int) {
            for (shift in intArrayOf(28, 21, 14, 7)) if (n ushr shift != 0) write((n ushr shift and 0x7F) or 0x80)
            write(n and 0x7F)
        }

        fun number(n: Long) {
            val bytes = n.toBigInteger().toByteArray().dropWhile { it.toInt() == 0 }
            write(bytes.size)
            bytes.forEach { write(it.toInt()) }
        }

        fun withLength(content: Out) {
            if (content.size() < 31) write(content.size()) else { write(31); uintvar(content.size()) }
            content.writeTo(this)
        }
    }

    /** [type]: content type, as a WSP number or as text. */
    private fun Out.part(type: (Out) -> Unit, utf8: Boolean, name: String, data: ByteArray) {
        val contentType = Out().apply {
            type(this)
            raw(0x85); text(name)
            if (utf8) raw(0x81, 0xEA)
        }
        val headers = Out().apply {
            withLength(contentType)
            raw(0xC0, 0x22); text("<$name>")  // Content-ID
            raw(0x8E); text(name)             // Content-Location
        }
        uintvar(headers.size())
        uintvar(data.size)
        headers.writeTo(this)
        write(data, 0, data.size)
    }

    /** One picture, and a text if there is one, for one person. [id] is found again in Android's copy of the message. */
    fun build(id: String, to: String, text: String, gif: Boolean, picture: ByteArray, now: Long = System.currentTimeMillis()): ByteArray {
        val file = if (gif) "picture.gif" else "picture.jpg"
        val smil = "<smil><head><layout><root-layout/><region id=\"Image\" top=\"0\" left=\"0\" height=\"80%\" width=\"100%\" fit=\"meet\"/>" +
            "<region id=\"Text\" top=\"80%\" left=\"0\" height=\"20%\" width=\"100%\" fit=\"scroll\"/></layout></head>" +
            "<body><par dur=\"5000ms\"><img src=\"$file\" region=\"Image\"/>" +
            (if (text.isEmpty()) "" else "<text src=\"text.txt\" region=\"Text\"/>") + "</par></body></smil>"
        val out = Out()
        out.raw(0x8C, 0x80)                                            // message type: m-send-req
        out.raw(0x98); out.text(id)                                    // transaction id
        out.raw(0x8D, 0x92)                                            // version 1.2
        out.raw(0x85); out.number(now / 1000)                          // date
        out.raw(0x89, 0x01, 0x81)                                      // from: the network fills in the number
        out.raw(0x97); out.text(if ('@' in to) to else "$to/TYPE=PLMN")
        out.raw(0x8A, 0x80)                                            // class: personal
        out.raw(0x88); out.withLength(Out().apply { raw(0x81); number(7 * 86_400L) })  // expires in a week
        out.raw(0x8F, 0x81)                                            // priority: normal
        out.raw(0x86, 0x81, 0x90, 0x81)                                // no delivery or read reports
        out.raw(0x84)                                                  // content type, always the last header
        out.withLength(Out().apply {
            raw(0xB3)                                                  // application/vnd.wap.multipart.related
            raw(0x8A); text("<smil.xml>")
            raw(0x89); text("application/smil")
        })
        out.uintvar(if (text.isEmpty()) 2 else 3)
        out.part({ it.text("application/smil") }, false, "smil.xml", smil.toByteArray())
        out.part({ it.raw(if (gif) 0x9D else 0x9E) }, false, file, picture)
        if (text.isNotEmpty()) out.part({ it.raw(0x83) }, true, "text.txt", text.toByteArray())
        return out.toByteArray()
    }

    /** Whether the network's answer ("M-Send.conf") says yes. An answer that can't be read counts as yes: it did arrive. */
    fun accepted(answer: ByteArray?): Boolean {
        val b = answer?.map { it.toInt() and 0xFF } ?: return true
        var i = 0
        while (i + 1 < b.size) when (b[i]) {
            0x8C, 0x8D -> i += 2                                       // message type, version
            0x98 -> { while (i < b.size && b[i] != 0) i++; i++ }       // transaction id
            0x92 -> return b[i + 1] == 0x80                            // response status: Ok
            else -> return true
        }
        return true
    }
}
