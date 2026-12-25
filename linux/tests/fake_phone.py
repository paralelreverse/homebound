"""A phone for trying the desktop app: pairs, connects, and answers with sample data.

    python3 tests/fake_phone.py "homebound://pair?..." <file that lists what the PC asked for>
"""

import base64
import json
import struct
import sys
import threading
import time
import urllib.parse
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_e2e import PhoneClient  # noqa: E402
from test_link import LivePhone  # noqa: E402

NOW = int(time.time() * 1000)
MIN, HOUR, DAY = 60_000, 3_600_000, 86_400_000


def png(r, g, b, size=64) -> str:
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\0" + bytes((r, g, b)) * size for _ in range(size))
    return base64.b64encode(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
                            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")).decode()


def photo(w=640, h=480) -> bytes:
    """A picture that shows whether it is complete, upright and undistorted: blue to orange, with a white disc top left."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\0" + b"".join(
        b"\xff\xff\xff" if (x - w // 4) ** 2 + (y - h // 4) ** 2 < (h // 8) ** 2 else bytes((40 + 200 * y // h, 120, 220 - 180 * y // h))
        for x in range(w)) for y in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


THREADS = [
    {"id": 1, "number": "+15550101", "name": "Ana & Ben", "date": NOW - 4 * MIN, "text": "See you at 7 <3", "sent": False, "unread": 2},
    {"id": 2, "number": "+15550102", "name": "", "date": NOW - 3 * HOUR, "text": "Your parcel arrives today", "sent": False, "unread": 0},
    {"id": 4, "number": "", "name": "Ana & Ben, Carla <3, +15550105", "date": NOW - 5 * HOUR, "text": "Saturday then!", "sent": False,
     "unread": 0, "group": [{"number": "+15550101", "name": "Ana & Ben"}, {"number": "+15550104", "name": "Carla <3"},
                            {"number": "+15550105", "name": ""}]},
    {"id": 3, "number": "+15550103", "name": "Dentist", "date": NOW - 2 * DAY, "text": "Thanks, that works for me.", "sent": True, "unread": 0},
]
MESSAGES = [
    {"date": NOW - 30 * MIN, "text": "Are you coming tonight?", "sent": False},
    {"date": NOW - 20 * MIN, "text": "Yes! Should I bring something? I could make the salad from last time, everybody liked "
                                     "it, and I still have some bread as well.", "sent": True},
    {"date": NOW - 5 * MIN, "text": "Just yourself :)", "sent": False},
    {"date": NOW - 4 * MIN, "text": "See you at 7 <3", "sent": False},
]
GROUP = [
    {"date": NOW - 7 * HOUR, "text": "Who has time on Saturday?", "sent": False, "mms": True, "from": "Carla <3"},
    {"date": NOW - 6 * HOUR, "text": "I do", "sent": True, "state": "sent", "mms": True},
    {"date": NOW - 5 * HOUR, "text": "Saturday then!", "sent": False, "mms": True, "from": "+15550105"},
]
PICTURES = [
    {"date": NOW - 3 * DAY, "text": "", "sent": False, "mms": True, "pictures": [{"id": "14", "type": "image/png"}, {"id": "gone", "type": "image/png"}]},
    {"date": NOW - 2 * DAY, "text": "Thanks, that works for me.", "sent": True, "state": "sent"},
]
NOTIFICATIONS = [
    {"key": "a", "package": "org.mail", "app": "Mail", "title": "Library", "text": "Two books are due on Friday.",
     "time": NOW - 50 * MIN, "actions": ["Archive", "Delete"]},
    {"key": "b", "package": "org.chat", "app": "Chat", "title": "Family", "text": "Mum: The photos are <b>lovely</b> & I printed two",
     "time": NOW - 6 * MIN, "reply": "Reply", "actions": ["Mark as read"]},
]


def folder(path):
    if not path:
        return [{"name": "Internal storage", "path": "primary", "dir": True}, {"name": "SD card", "path": "sd-1", "dir": True}]
    return [{"name": n, "path": f"{path}/{n}", "dir": True, "size": 0, "time": NOW} for n in ("DCIM", "Documents", "Download")] + [
        {"name": "R&D notes.txt", "path": f"{path}/R&D notes.txt", "dir": False, "size": 14, "time": NOW - DAY}]


def main(uri: str, asked: str) -> None:
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(uri).query))
    phone = PhoneClient("127.0.0.1", int(q["p"]), q["fp"])
    st, creds, _ = phone.call("POST", "/api/v1/pair", {"token": q["t"], "device_name": "Pixel & Co", "phone_id": "0123" * 16,
                                                       "model": "Pixel 9", "os": "Android 16"})
    assert st == 200, creds
    phone.auth = f"Bearer {creds['device_id']}.{creds['device_key']}"
    # a small backup, with a photo that was deleted from the phone afterwards
    for path, category, day in (("primary/DCIM/Camera/IMG_1.jpg", "photos", 3), ("primary/DCIM/Camera/R&D <party>.jpg", "photos", 2),
                                ("primary/DCIM/Camera/VID_1.mp4", "files", 1), ("primary/Documents/Rent.pdf", "files", 40)):
        phone.upload(path, category, f"content of {path}".encode(), mtime=(NOW - day * DAY) // 1000)
    phone.call("POST", "/api/v1/files/deleted", {"paths": ["primary/DCIM/Camera/R&D <party>.jpg"]})
    live = LivePhone(phone)
    stored = 0

    def store():
        """Accepts the files the PC sends."""
        nonlocal stored
        sent = [m for m in live.messages if m["type"] == "file"]
        for m in sent[stored:]:
            phone.call("GET", f"/api/v1/link/transfers/{m['transfer']}")
            phone.call("POST", f"/api/v1/link/transfers/{m['transfer']}/result", {})
        stored = len(sent)

    def give(m):
        st, r, _ = phone.call("PUT", f"/api/v1/link/transfers/{m['transfer']}", raw=b"from the phone")
        return {} if st == 200 else {"error": str(r)}

    def picture(m):
        if m["picture"] not in ("14", "out:1"):
            return {"error": "This picture is gone."}
        if "transfer" not in m:
            return {"jpeg": base64.b64encode(photo()).decode()}
        st, r, _ = phone.call("PUT", f"/api/v1/link/transfers/{m['transfer']}", raw=photo())
        return {} if st == 200 else {"error": str(r)}

    def send_picture(m):
        st, data, _ = phone.call("GET", f"/api/v1/link/transfers/{m['transfer']}")
        return send(m, mms=True, key=m["key"], pictures=[{"id": "out:1", "type": "image/jpeg"}]) if (st, data) == (200, photo()) else {
            "error": f"The picture didn't arrive: {st}"}

    def send(m, **more):
        """The first text and the first picture fail: no signal.  Later ones are sent."""
        first = not any(x.get("state") and bool(x.get("mms")) == bool(more) for x in MESSAGES)
        x = {"date": int(time.time() * 1000), "text": m["text"], "sent": True, "state": "sending", **more}
        MESSAGES.append(x)

        def answer():
            time.sleep(2)
            x.update(state="failed", error="The phone has no signal.") if first else x.update(state="sent")
            live.event("sms.status", state=x["state"], number=m["number"], name="Ana & Ben", text=m["text"], error=x.get("error", ""),
                       picture=bool(more))
            live.event("sms.changed")
        threading.Thread(target=answer, daemon=True).start()
        return {"thread": 1}
    live.answers.update({
        "sms.send": send,
        "mms.send": send_picture,
        "sms.picture": picture,
        "sms.threads": lambda m: {"threads": THREADS},
        "sms.messages": lambda m: {"messages": {1: MESSAGES, 3: PICTURES, 4: GROUP}.get(m["thread"], MESSAGES[:1]), "more": m["thread"] == 1 and "before" not in m},
        "contacts": lambda m: {"contacts": [{"name": "Ana & Ben", "number": "+15550101"}, {"name": "Dentist", "number": "+15550103"}]},
        "files.list": lambda m: {"entries": folder(m["path"])},
        "files.get": give,
        **{k: (lambda m: {}) for k in ("ring", "clipboard", "media", "call.silence", "notification.reply",
                                       "notification.action", "notification.dismiss")},
    })
    live.event("info", features={k: True for k in ("notifications", "messages", "calls", "files", "media", "devices", "clipboard", "ring")})
    live.event("battery", level=82, charging=False)
    live.event("devices", items=[{"name": "Galaxy Buds2 Pro", "kind": "headset", "battery": 55}, {"name": "Fossil Q", "kind": "watch"}])
    live.event("icon", package="org.mail", png=png(200, 70, 60))
    live.event("icon", package="org.chat", png=png(60, 140, 90))
    live.event("notifications", items=NOTIFICATIONS)
    live.event("media", players=[{"id": "org.music", "app": "Music", "title": "Blue in Green", "artist": "Miles Davis", "playing": True}])
    print("connected", flush=True)
    while not live.ended.wait(0.3):
        store()
        Path(asked).write_text("\n".join(json.dumps(m) for m in live.messages if m["type"] not in ("ping", "welcome")))


if __name__ == "__main__":
    main(*sys.argv[1:])
