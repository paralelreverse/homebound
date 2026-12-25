# Proto-link protocol (v1)

All traffic is HTTPS (TLS 1.2+, TLS 1.3 when the phone supports it) on TCP port **47800**.
The PC uses a self-signed RSA-2048 certificate generated on first start. The phone never
trusts a certificate authority: it pins the certificate's SHA-256 fingerprint that it got
from the pairing QR code, so nobody else on the network can impersonate the PC or read
the traffic.

## Discovery (UDP 47801)

The phone first tries the last address that worked and the addresses in the QR code.
If none answers, it broadcasts on the LAN:

```json
{"t": "homebound-discover", "server_id": "<id>"}
```

The PC answers (unicast) with `{"t": "homebound-here", "server_id", "name", "port"}`.
The phone then connects with TLS; a spoofed answer fails the certificate pin.

## Pairing

The PC shows a QR code containing:

```
homebound://pair?v=1&id=<server id>&n=<PC name>&h=<ip>,<ip>&p=47800&dp=47801&fp=<sha256 of cert>&t=<one-time token>
```

`POST /api/v1/pair {token, device_name, model, os, phone_id}` → `{device_id, device_key, server_id, server_name, continued}`.
`phone_id` lets the PC recognise a phone that is paired again: `sha256("<ANDROID_ID>:<server id>")` in hex, so it means
nothing to other PCs. Android keeps this id when the app is reinstalled, not after a factory reset. `continued: true`: the
phone keeps its `device_id` and its backup, with a new `device_key`; the earlier key stops working. Apps before 1.3 send no
`phone_id` and count as a new phone each time. The PC stores only `sha256(phone_id)`.
The token is single-use and expires after 10 minutes. The PC stores only `sha256(device_key)`.
A token made "for a new phone" (`pair --restore`, or the checkbox on the PC) also gives the phone
restore access (see [Restore](#restore)).
All other calls send `Authorization: Bearer <device_id>.<device_key>`.

## Backup session

| Call | Purpose |
|---|---|
| `GET /api/v1/hello` | identity check (no auth) |
| `POST /api/v1/session/start {replace_videos, manual, phone_id}` | starts a run; tells the PC whether to make phone-sized video copies and whether the user pressed "Back up now". `phone_id` as in [Pairing](#pairing), for phones paired before 1.3. The answer has `warnings: [{id, title, text}]` (problems with the PC's drives, which the phone shows to the user) and `warn_after_days` (after how many days without a backup the phone warns, 0 = never); both are missing from PCs before 1.3. `latest_version` is the newest version of Proto-link that the PC knows of, at least its own; the phone tells the user if that is newer than itself (missing from PCs up to 1.3.1) |
| `POST /api/v1/files/check {files:[{path, sha256, size, category}]}` | → `{results:[{path, status: have/need/invalid}]}` (≤ 2000 per call) |
| `POST /api/v1/uploads {path, category, size, mtime, sha256}` | → `{id, offset}`; an unfinished upload of the same file resumes |
| `PUT /api/v1/uploads/<id>` + `X-Upload-Offset` | append bytes; wrong offset → `409 {offset}`. The newest connection counts: asking for the offset (with either request) or sending again ends an older connection that is still sending the same upload |
| `GET /api/v1/uploads/<id>` | → `{offset}` (resume after a dropped connection). It can be a little less than what was received: with encrypted backups, the PC only keeps whole pieces of 256 KB when it is restarted |
| `POST /api/v1/uploads/<id>/complete` | PC verifies SHA-256, fsyncs, files it; `422` if corrupted |
| `POST /api/v1/files/deleted {paths}` | marks files gone from the phone (the PC keeps them) |
| `GET /api/v1/files/known?after=<path>` | the files the PC believes to be on this phone → `{items:[{path, category}], next}`. After `continued: true` the phone compares them once with what it really has, and reports the others with `files/deleted` |
| `GET /api/v1/files/lost?after=<path>` | this phone's files that are missing or damaged on the PC → `{checking, items:[{path, sha256}], next}`. `checking: true`: the quick check that `session/start` begins isn't finished, so ask again. `404` from a PC before 1.3 |
| `GET /api/v1/transcodes` | → `{pending, items:[{orig_sha256, path, out_sha256, out_size, orig_size}]}` |
| `GET /api/v1/transcodes/<sha>/download` | the small copy; supports `Range: bytes=N-`. The PC first reads the original back from the drive (not again within 10 minutes, for resuming), so the answer can take minutes, and answers `409 original_not_safe` when it can't confirm it: the phone then keeps its own |
| `POST /api/v1/transcodes/<sha>/replaced` | phone swapped its copy; the PC keeps the small copy for restores (`transcode.keep_small_copies`, default on) or deletes it |
| `POST /api/v1/transcodes/<sha>/discard` | phone no longer has that video unchanged |
| `POST /api/v1/session/finish {status, stats}` | records the "last backup" time and stats. Only `status: "ok"` counts as a complete backup |

### Paths and categories

Phone paths are `<volume>/<path>`: `primary/DCIM/Camera/a.jpg`, `sd-1234-ABCD/Music/b.mp3`,
`exports/sms.xml`, `apps/<package>/base.apk`.
Categories: `photos videos music files messages calls contacts calendar apps`.

### How "only new files" works

1. The phone keeps a local index `(path, size, mtime) → sha256`. Unchanged files are skipped
   without reading them.
2. New/changed files are hashed and sent to `files/check`. The PC answers `have` when it already
   has that content at that path, when it is the PC's own downscaled copy of a video, or when the
   same content exists under another path (moved file: the PC hard-links it, no upload).
3. Only `need` files are uploaded. If the phone's index is lost (reinstall), step 2 still prevents
   re-uploading anything.
4. On a phone with restore access, `have` also covers content from the backups it may restore: a
   restored file is hard-linked from the old phone's backup, and a restored 1080p copy is recognised
   as the small copy of the old phone's 4K original (filed with its original, never transcoded again).

### When the PC lost a file

A phone that skips unchanged files would never notice that the PC's copy is gone. So at `session/start` the PC
looks whether all of that phone's files are on the drives with the right size, and in between it reads every
file once in 30 days and compares its SHA-256 (`check_every_days` in the configuration, 0 = never). A bad file is
replaced by another good copy on the drives if there is one (mirror, duplicate). Otherwise `files/check` answers
`need` for it again, and `files/lost` lists it. The phone forgets that these files were backed up and sends them
through the normal steps. Files on a drive that isn't connected are not lost.

## Restore

A phone may always restore its own backup. Other phones' backups need **restore access**, granted
on the PC (pairing "for a new phone", the *Restore others* switch, `homebound allow-restore`).
Otherwise these calls answer `403 restore_not_allowed`.

| Call | Purpose |
|---|---|
| `GET /api/v1/restore/sources` | → `{restore_access, sources:[{id, name, model, os, last_backup, this_phone, allowed, categories:{<cat>:{files, bytes, deleted_files, deleted_bytes}}, small_video_bytes}]}`; `categories` is empty for sources that aren't allowed |
| `GET /api/v1/restore/<source>/manifest?categories=photos,videos&after=<path>&limit=2000&deleted=1` | one page, sorted by path: `{items:[{path, category, size, mtime, sha256, small:{sha256, size, available}\|null}], next: <path>\|null}`; pass `next` as `after` for the following page. `deleted=1` includes files deleted on that phone after they were backed up; those items have `deleted: true` |
| `GET /api/v1/restore/<source>/browse?path=<folder>&search=<words>&deleted=1&categories=photos,files&offset=0&limit=500` | one folder of the backup: `{folders:[{name, path, files, bytes}], files:[…items as in the manifest, newest first], more}`. An empty `path` is the top: `primary`, `sd-…`. Files deleted on the phone are included and marked; `deleted=1` returns only those. With `search`: no folders, but every file in and below `path` whose path contains all the words. While `more` is true, ask again with `offset` = number of files received. Servers up to 1.3.1 answer `404 not_found` |
| `GET /api/v1/restore/<source>/file?path=<phone path>[&small=1][&verify=1]` | the file (or its 1080p copy); supports `Range: bytes=N-` and `bytes=N-M`; `404 no_small_copy`, `404 file_missing` / `file_damaged` if there is no good copy, `507` if its drive is unplugged and no other drive has it |

`small` describes the PC's 1080p copy of a video. `available: false` means the PC no longer has the
copy (it was deleted after delivery), but the phone can still use the checksum to recognise that a
video it already has is that copy.

When the drive that holds a file is not connected, or the file there is missing or known to be damaged, the PC sends the
copy on the mirror drive (or any other drive) instead. It only compares the size then. If the checksum is wrong, the
phone asks once more with `verify=1`: the PC now reads its copies completely, repairs the bad one, and only sends one that is
right. PCs before 1.3 ignore `verify`.

The phone checks every file against `sha256` before moving it into place, and adds it to its local
index, so the next backup only sends `files/check`.

## Phone link

While the phone is at home it stays connected, so the desktop app can show and use it live. The phone
always calls the PC; nothing listens on the phone. `GET /api/v1/hello` answers `"link": true` only while the
desktop app runs (a server without a screen has no use for it); otherwise the calls below answer `503 link_off`.

| Call | Purpose |
|---|---|
| `GET /api/v1/link/stream` | stays open: the PC sends one JSON message per line. At least a `ping` every 40 seconds. A new stream replaces the phone's older one |
| `POST /api/v1/link/events {events:[...]}` | news and answers from the phone (≤ 500 per call) |
| `POST /api/v1/link/transfers {name, size}` | the phone wants to send a file → `{id}` |
| `PUT /api/v1/link/transfers/<id>` | the file's bytes. The PC stores it in Downloads under a free name, only when it is complete |
| `GET /api/v1/link/transfers/<id>` | a file the PC offered with `file` |
| `POST /api/v1/link/transfers/<id>/result {error?}` | the phone stored that file, or why not |

Messages from the PC have a `type`, and an `id` when an answer is expected. The phone answers with the event
`{type: "reply", to: <id>, ...}`, or with `error`: a sentence for the user.

| PC → phone | Fields | Answer |
|---|---|---|
| `sms.threads` | | `threads: [{id, number, name, date, text, sent, state, unread, group?}]`. `group: [{number, name}]` when several people take part; `number` is then empty, because `sms.send` reaches only one person |
| `sms.messages` | `thread`, `before?` (date), `pictures?` | `messages: [{date, text, sent, state, error, failed, mms, from?, pictures?, key?}]` oldest first, `more`. With `pictures: true` (PCs after 1.3.1), `pictures: [{id, type}]` lists a message's pictures; otherwise `text` only mentions them. `key`: of a picture message sent with `mms.send`. `from`: who wrote it, only in groups. `state`: empty (received), `sending`, `sent`, `failed` or `unconfirmed` (the mobile network never answered); `error`: why, for the user. Phones before 1.3 only have `failed` |
| `sms.send` | `number`, `text`, `key` | `thread`, as soon as Android has the text. The result comes later as `sms.status`. The same `key` again doesn't send again |
| `sms.picture` | `picture` (its id), `size?`, `transfer?` | `jpeg` (base64), upright and with at most `size` pixels on its longer side (64 to 1600, normally 480). With `transfer`, the phone uploads the picture as it is instead |
| `mms.send` | `number`, `text` (may be empty), `key`, `transfer` | `thread`, as soon as Android has the message. The phone fetches the picture with `transfer`, shrinks it to what the SIM card's settings allow (at most 1 MB) and sends it as a new JPEG without place or camera details; a GIF that is small enough stays as it is. The result comes as `sms.status`. An own request, because phones up to 1.3.1 would send the text without the picture |
| `contacts` | | `contacts: [{name, number}]` |
| `files.list` | `path` (empty: the storages) | `entries: [{name, path, dir, size, time}]` |
| `files.get` | `path`, `transfer` | after the upload |
| `file` | `transfer`, `name`, `size`, `folder` (empty: Download); from a backup also `mtime`, `sha256` | with `sha256`: if that folder already has a file with this name and content, the phone doesn't store a second one and reports that as the transfer's error |
| `notification.reply` / `.action` / `.dismiss` | `key`, `text` / `index` | |
| `media` | `player`, `command`: play, pause, next, previous | |
| `clipboard` | `text` | |
| `call.silence`, `ring {on}` | | |

| Phone → PC | Fields |
|---|---|
| `info` | `features: {notifications, messages, calls, files, media, devices, clipboard, ring}`: `true`, `"off"` or `"permission"` (still missing) |
| `battery` | `level`, `charging` |
| `devices` | `items: [{name, kind, battery}]`: what is connected to the phone by Bluetooth. `kind`: headphones, headset, speaker, watch, glasses, keyboard, mouse, gamepad, computer or empty; `battery` in percent, if known |
| `notifications` | `items`: all current ones, after connecting |
| `notification`, `notification.removed` | `key, package, app, title, text, time, silent, dismissable, reply, actions` / `key` |
| `icon` | `package`, `png` (base64), once per connection |
| `call` | `state`: ringing, talking, idle; `number`, `name`, `missed` |
| `media` | `players: [{id, app, title, artist, playing}]` |
| `sms.changed` | |
| `sms.status` | the mobile network's answer to a text or picture sent from the PC: `state` (`sent`, `failed`), `number`, `name`, `text`, `error`, `picture` (true for a picture message). "Sent" means that the network took it, not that it was received |
| `clipboard`, `share` | `text` |

Dates are milliseconds. Each feature can be switched off on the phone, which then refuses it. The PC keeps
messages and notifications only in memory. The phone deletes nothing on request of the PC.

### For the desktop

The desktop app answers on the session bus: `io.github.homebound.Homebound`, object `/io/github/homebound/Devices`,
interface `io.github.homebound.Devices`. `List()` returns JSON: `[{id, name, battery, devices: [{name, kind, battery}]}]`,
one entry for each connected phone. The signal `Changed` says that it is worth asking again. ProtOS shows this in its
corner panel.

## Admin page (optional, TCP 47802)

`homebound serve --web` (and the TrueNAS image) also serves a browser page over HTTPS with the same
certificate. It uses HTTP Basic auth (user `admin`, PBKDF2-SHA256 password hash in the config,
1-second delay after a wrong password). Every `POST` must carry `X-Homebound: 1`, which a
cross-site form can't send. Phones never use this port.
