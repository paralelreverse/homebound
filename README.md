# Proto-link

**The app that unites all of your devices.** Use your Android phone from your Linux PC, and back it up
automatically every time you come home.
(Before version 1.2 this app was called Homebound.)

> **Alpha stage.** This is an early test version and may have bugs that lose or damage data. Keep a
> separate backup of anything you can't afford to lose. You test and use it entirely at your own risk:
> any liability for what happens is strictly yours.

* **Pair once** with a QR code. After that the phone backs up by itself whenever it joins the
  Wi-Fi network your PC is on (no app to open, no button to press).
* **Phone link**: while the phone is at home, read and write text messages, see and answer
  notifications, see who is calling and silence the phone, browse its files, send files, links and copied
  text both ways, control its music, and make it ring when you can't find it. Everything you do from the PC also works while
  the phone is locked. No debugging mode, no cloud, no account.
* **Everything that's reachable** without root: photos, videos, music & recordings, documents,
  downloads, WhatsApp/Telegram media, SD cards, **SMS & MMS, call log, contacts, calendars**, and
  optionally the APK files of your installed apps.
* **Only what's new**: unchanged files are never re-read or re-sent, moved files are recognised by
  their checksum, and interrupted transfers resume where they stopped.
* **Encrypted**: TLS with the PC's certificate pinned during pairing; every file is verified with
  SHA-256 before it counts as backed up.
* **Several hard drives**: choose which drive stores which kind of data, overflow to the next drive
  when one is full or unplugged, and optionally mirror everything to a second drive.
* **Encrypted backup drives, if you want**: a lost or stolen drive then shows neither your files nor their names.
  See [Encrypted backups](#encrypted-backups).
* **4K videos**: the original stays on your PC's drive in full quality. The GPU (VA-API on
  AMD/Intel, NVENC on NVIDIA) makes a 1080p copy, which replaces the original on the phone once the
  original is safely stored, so the phone keeps a watchable, much smaller version.
* **Restore to a new phone**: from the app, bring a phone's backup onto a new phone: photos, videos
  (as the small copies if you like), music, files, messages, call log, contacts, calendar and apps.
  Files already on the phone are skipped, and the PC recognises everything afterwards, so nothing is
  uploaded twice.
* **Runs on a NAS too**: a Docker image for TrueNAS SCALE (or any Docker host), managed from a
  browser admin page.

```
 Phone (Android app)                               PC (Flatpak app)
 ───────────────────                               ────────────────────────────────
 Wi-Fi connects ──► WorkManager job                 HTTPS server :47800 ◄── UDP discovery :47801
   find PC (last IP / UDP broadcast)  ──TLS──►      pairing, device keys
   export SMS, calls, contacts, calendar            index of backed-up files (SQLite)
   scan storage, skip unchanged files               drives: per-category, overflow, mirror
   hash → "which do you need?"  ───────────►        resumable uploads, SHA-256 check, versions
   upload missing files (resumable) ───────►        GPU transcoder: 4K → 1080p (ffmpeg)
   download 1080p copies ◄─────────────────          keeps the 4K original
   swap them in, free space
```

## Install

Download both files from the [Releases page](https://github.com/paralelreverse/homebound/releases)
(while this repository is private, only people with access to it can, signed in to GitHub):

* **Phone** (Android 8 or newer): open `Proto-link-<version>.apk` on the phone and allow your browser or
  file manager to install apps when Android asks. Newer versions install over older ones and keep the
  pairing. A debug build you made yourself has to be uninstalled first, because it's signed with another key.
* **Linux PC** (64-bit Intel/AMD):

  ```sh
  flatpak install --user ./Proto-link-<version>-x86_64.flatpak
  flatpak run io.github.homebound.Homebound
  ```

  If Flatpak can't find the GNOME runtime, add Flathub first:
  `flatpak remote-add --user --if-not-exists flathub https://flathub.org/repo/flathub.flatpakrepo`

Use the same version on both, then continue with [First start](#first-start). `SHA256SUMS.txt` on the
Releases page lets you check the downloads. For a NAS, see [truenas/README.md](truenas/README.md).

## Repository layout

| Folder | What |
|---|---|
| `linux/` | PC app: Python 3 backup server (no third-party dependencies except `segno` for QR codes), GTK 4 + libadwaita UI, Flatpak manifest |
| `android/` | Android app (Kotlin, Jetpack Compose, WorkManager, OkHttp) |
| `truenas/` | Docker image + compose file for TrueNAS SCALE, with its own [README](truenas/README.md) |
| `docs/PROTOCOL.md` | network protocol |
| `docs/ENCRYPTION.md` | encrypted backups: what they protect, and the file format |
| `AGENTS.md`, `TASKS.md`, `CHANGELOG.md` | rules for AI agents working side by side, open tasks, what was done |
| `tools/agents.py` | shows which agent is working on what |
| `.github/workflows/build.yml` | tests and builds every pull request, and publishes releases |

---

## Linux PC

### Build the Flatpak yourself

```sh
flatpak install flathub org.gnome.Platform//50 org.gnome.Sdk//50
cd linux
flatpak-builder --user --install --force-clean build-dir io.github.homebound.Homebound.yml
flatpak run io.github.homebound.Homebound
```

The build compiles ffmpeg 8.1 with VA-API, NVENC/NVDEC and x264, so the first build takes a while.

To make a single-file bundle you can copy to another computer:

```sh
flatpak-builder --repo=repo --force-clean build-dir io.github.homebound.Homebound.yml
flatpak build-bundle repo homebound.flatpak io.github.homebound.Homebound
```

### First start

1. **Storage** tab → *Add Drive or Folder* and pick a folder on your backup HDD
   (e.g. `/mnt/hdd1/PhoneBackup`). Add more drives if you like and choose under *What goes where*
   which drive stores videos, photos, messages, and so on. *Mirror everything to* keeps a second copy
   on another drive.
2. **Phones** tab → *Pair Phone* and scan the QR code with the Android app.
3. Leave *Run in the background* on: closing the window keeps the server running, and it starts at
   login (through the XDG Background portal).

Each location gets a small `.homebound-location` marker file. If a drive is unplugged its mount point
has no marker, so Proto-link never writes into the empty mount point by mistake. It uses the next drive
instead and shows the location as *offline*.

**Drives mounted somewhere else** than `/media`, `/run/media`, `/mnt` or your home folder need one extra permission:

```sh
flatpak override --user --filesystem=/srv/backup io.github.homebound.Homebound
```

**Firewall**: allow TCP 47800 and UDP 47801 on your home network, for example
`sudo ufw allow 47800/tcp && sudo ufw allow 47801/udp` or
`sudo firewall-cmd --permanent --add-port=47800/tcp --add-port=47801/udp && sudo firewall-cmd --reload`.

**GPU encoding**: the *Videos* tab shows which encoders were detected.
* AMD: works with the Mesa drivers that come with the Flatpak runtime.
* Intel: `flatpak install flathub org.freedesktop.Platform.VAAPI.Intel//25.08`.
* NVIDIA: proprietary driver 530 or newer. Flatpak installs the matching `GL.nvidia` extension.
* With no usable GPU it falls back to the CPU (x264), which is much slower.

### Phone link

The phone connects by itself within a few seconds of joining your Wi-Fi, if Proto-link runs on the PC (also in
the background). In the phone app, under *Phone link*, allow what you want to use:

* **Notifications** and **Music** need Android's "notification access". If Android greys it out for an app that
  wasn't installed from a store: *Settings › Apps › Proto-link › ⋮ › Allow restricted settings*.
* **Unrestricted battery** lets it connect while the phone is in your pocket.
* To send something from the phone: *Share › Send to PC* in any app, or *Send clipboard* in its notification.

**Pictures in messages**: click a picture to see it larger and to save it. The button next to the text field adds one to
your message. It is sent as an MMS from the phone, which needs mobile data and may cost extra, depending on your mobile plan. The
phone makes the picture small enough for the network and leaves out where it was taken.

Good to know: Android hides one-time codes from apps like this one, and encrypted chat messages (RCS) with their pictures
may be missing from *Messages*. Videos and other attachments are only shown on the phone, and a group can only be
answered there.

### Where files go

```
/mnt/hdd1/PhoneBackup/
  Pixel 9/
    Photos/DCIM/Camera/IMG_20261201_101010.jpg
    Videos/DCIM/Camera/VID_20261201_101500.mp4       ← 4K original
    Music/Music/...
    Files/Download/..., Files/Android/media/com.whatsapp/...
    Messages/sms 2026-12-10 18-30-05.xml             ← new snapshot whenever messages change
    Call log/calls 2026-12-10 18-30-05.xml
    Contacts/contacts 2026-12-10 18-30-05.vcf
    Calendar/calendar 2026-12-10 18-30-05.ics
    Apps/apps.json, Apps/org.example.app/base.apk     ← apps you installed (not system apps)
    .versions/...                                    ← older versions of files that changed
    .damaged/...                                     ← files the backup check found damaged, after they were replaced
    .transcoded/...                                  ← 1080p copies, for restoring a new phone
```

Files deleted on the phone are **kept** on the PC. With encryption turned on, there is only an `Encrypted` folder instead.

### Encrypted backups

Off by default. *Storage → Encrypt backups → Turn On…* asks for a password and then encrypts everything on all backup
drives, also what is already there. Backing up, restoring, the mirror drive and the backup check work as before, and
nothing changes on the phone.

* **Keep the password in a safe place, away from the PC.** The PC keeps the key, so you don't have to type anything while
  it works, and you can set a new password there if you forget it. But if the PC is gone *and* the password is lost, nobody
  can open the backup.
* You can no longer look at your files with the file manager. Use the folder button next to the phone under *Phones*, or the phone.
* **Without this PC:** install Proto-link on another one and use *Storage → Open an encrypted backup*, or run
  `homebound decrypt <drive> <folder>`. The drive and the password are enough.
* It protects the drives, not the PC. Files that were on a drive before stay recoverable with special tools
  until the space is used again.

What exactly is protected, and the file format: [docs/ENCRYPTION.md](docs/ENCRYPTION.md).

### Headless / without Flatpak

The server runs without a desktop too (e.g. on a home server or NAS):

```sh
pipx install ./linux        # or: cd linux && python3 -m homebound ...
homebound add-location /mnt/hdd1/PhoneBackup
homebound add-location /mnt/hdd2/PhoneBackup
homebound status            # shows location ids, and what needs attention
homebound assign videos <id-of-hdd2>
homebound mirror <id> | none
homebound encryption        # is the backup encrypted?  Also: on | off | password
homebound decrypt <drive> <folder>  # get the files back from an encrypted drive (needs only its password)
homebound encoders          # detect VA-API / NVENC
homebound serve             # run the server (e.g. from a systemd user service)
homebound pair              # in a second terminal: prints the pairing QR code
homebound pair --restore    # ... for a new phone that should restore another phone's backup
homebound allow-restore "Pixel 9" [--off]   # same permission for a phone that's already paired
```

**Browser admin page.** For a server without a screen there's also a web page for everything the
desktop app does (pairing QR code, drives, videos, activity):

```sh
homebound set-password      # user "admin"; the page is HTTPS on port 47802
homebound serve --web
```

On TrueNAS or Docker, see [truenas/README.md](truenas/README.md).

### Tests

```sh
cd linux
python3 -m unittest tests/test_e2e.py tests/test_link.py tests/test_check.py tests/test_alerts.py tests/test_pairing.py tests/test_browse.py tests/test_updates.py tests/test_crypt.py -v
```

The end-to-end test starts the real HTTPS server and acts like a phone. It covers pairing (one-time
tokens, certificate pin, wrong keys), resumable upload, incremental check, moved-file detection,
versioning, export snapshots, corrupted-upload detection, unplugged-drive overflow, mirroring,
LAN discovery, a real 4K → 1080p transcode that keeps rotation, audio and the recording date,
restoring to a second phone (permission checks, paging, resumable downloads, files deleted on the old
phone, the small video copies, and the new phone's first backup re-using everything), and the admin
page (password, the cross-site-request header, pairing, settings).
It needs `ffmpeg` on `PATH`; without it the video test is skipped.

The Android app was also tested against the real server on an Android 16 emulator (reaching the PC at
`10.0.2.2`): pairing by deep link, the automatic backup on joining Wi-Fi, a 4K video uploaded and
swapped for its 1080p copy (rotation, audio and date kept; the PC copy byte-identical to the
original), exports of call log, SMS, contacts and calendar, and a repeat backup that sends nothing
when nothing changed. Restoring was tested there too: deleted photos, documents and music came back
byte-identical with their dates, the call log was written back, messages were restored through the
temporary default-SMS-app switch (texts and an MMS), a video already present as its 1080p copy was
recognised and skipped, the next backup uploaded nothing, and an app's APK went through download,
the "install unknown apps" permission and Android's install prompt (the final install was cancelled
at Google Play Protect's prompt for the unknown test APK).

---

## Android

### Build

Only needed to change the app; otherwise [install](#install) the finished APK. Open `android/` in
Android Studio and press Run, or:

```sh
cd android
./gradlew assembleDebug          # app/build/outputs/apk/debug/app-debug.apk
adb install app/build/outputs/apk/debug/app-debug.apk
```

Requires Android 8.0 or newer.

### Setup on the phone

1. Open Proto-link and tap **Scan QR code** (or *Paste code* with the code from the PC).
2. Allow the permissions the app lists:
   * **All files access**: read everything on internal storage and SD cards, and replace videos with
     their small copy.
   * **SMS, Call log, Contacts, Calendar**: needed for those exports.
   * **Unrestricted battery**: lets Android start the backup on its own when you get home.
3. Pick what to back up and when the small video copies should replace the originals: right away,
   or after a day, week or month.

### How the automatic backup works

* The app registers a Wi-Fi network callback with Android. Android wakes the app when a Wi-Fi
  network connects, even if the app isn't running. Android only delivers such a callback once, so the
  app re-arms it every 15 minutes and tells "same connection as before" from "just joined" by the
  network id. If you leave and come back within those 15 minutes, the re-arm or the hourly check
  picks it up instead.
* A background job then looks for the paired PC: first at its last address, then with a LAN broadcast.
  On any other network it finds nothing and quietly stops, so no location permission or Wi-Fi name is needed.
* At home it runs as a foreground service with a progress notification. An hourly check while on
  Wi-Fi catches anything missed (e.g. photos taken at home).
* If you leave mid-transfer, the next run resumes the partial file.

### The 4K → 1080p swap, step by step

1. The 4K video is uploaded and the PC verifies its SHA-256 and fsyncs it to disk.
2. The PC's GPU makes the 1080p copy (HEVC by default, keeping audio, rotation, recording date and HDR metadata).
   If it wouldn't save at least 15%, the phone keeps the original.
3. The phone downloads the copy to a hidden temp file next to the original and verifies its checksum.
4. Only if the phone's video is still byte-for-byte the one that was backed up, the copy replaces it.
   The file keeps its name and date, and the gallery is refreshed.

## Restoring

### After reinstalling the app on the same phone

Just pair it again. The PC recognises the phone and its backup continues: nothing is stored twice, also when you had
unpaired it. (Not after a factory reset: then follow the steps for a new phone.)

### Onto a new phone (or the same one after a reset)

1. Install Proto-link on the new phone and pair it. On the PC, tick **"This is a new phone that should
   restore another phone's backup"** before showing the code (or flip **Restore others** next to the
   phone afterwards; on the command line `homebound pair --restore` / `allow-restore`). A phone can
   always restore its *own* backup; other phones' backups need this permission.
2. In the app, **Restore from a backup › Choose a backup…**, pick the old phone and what to bring back:
   * **Phone-sized videos**: get the 1080p copies instead of the 4K originals, which stay on the PC.
   * **Also files deleted from the phone**: files that were backed up and later deleted on the old
     phone (e.g. to free up space). Off by default.
3. The restore runs in the background and resumes if Wi-Fi drops. Files go back into the same folders
   with their original dates (an SD card's files go to internal storage if that card isn't there).
   A file that's already on the phone is skipped. If a *different* file has the same name, both are
   kept. Nothing on the phone is deleted.
4. A few things need a tap, because Android asks the user:
   * **Call log** and **calendar** are written back as soon as you allow the permission. Calendars
     come back as local calendars named "… (restored)"; Google/Exchange calendars also return by
     signing in to the account.
   * **Contacts** open in your Contacts app's import.
   * **Messages**: only the default SMS app may write messages, so Proto-link asks to become it for a
     moment, restores SMS and MMS (skipping ones already there), then **Switch back** opens your
     messaging app, which asks to be the default again.
   * **Apps**: apps you installed yourself (not system apps) that are missing or older on the new
     phone are reinstalled one by one; Android asks you to confirm each. Their data (logins,
     settings, game progress) isn't part of an APK and isn't restored.
5. The next backup recognises every restored file by its checksum, so nothing is uploaded again; restored
   1080p videos count as the small copy of their 4K original.

The PC keeps the 1080p copies it made (about 10% extra space) so step 2's phone-sized videos are
available. To delete each copy once the phone has it instead, untick **Keep the copies** on the admin
page's Videos tab, or set `"keep_small_copies": false` under `transcode` in `config.json`.

### Single files, such as a deleted photo

* **On the phone:** **Restore from a backup › Choose a backup… › Choose single files…**. Go through the folders or
  search, tick the files and tap **Restore**. **Only deleted from the phone** lists what is no longer on that phone.
  Photos show a small picture; tap it to see it larger.
* **On the PC:** **Phones**, then the folder button next to the phone. Save a copy in Downloads, or put the file back
  on the phone while it is connected. The backup itself is never changed.

Files go back into the folder where they were, with their original date. If a different file has the same name, both
are kept.

### By hand

| What | How |
|---|---|
| Photos, videos, music, files | copy the folders back to the phone (USB, or any file transfer app) |
| Contacts | import the `.vcf` file in the Contacts app |
| Calendar | import the `.ics` file in your calendar app |
| SMS/MMS and call log | the XML files use the layout of the "SMS Backup & Restore" app, which can restore them |
| Apps | install the APKs from `Apps/`; `apps.json` lists everything that was installed |

## New versions

Once a day the PC asks GitHub whether a newer version is out, and tells you once: with a pop-up and a banner in the
desktop app, on the admin page, and on the phone after its next backup. You get a link to the download page; nothing is
downloaded or installed by itself. This is the only time Proto-link uses the internet. The request contains nothing about you, your
phones or your files, but like every website, GitHub sees your internet address. To turn it off, switch off
**Phones › Tell me about new versions** (admin page: **Storage › Safety**), or set `"check_updates": false` in `config.json`.

## Publishing a release

1. Set the new version everywhere (`python tools/check_version.py` lists files that disagree), raise
   `versionCode` in `android/app/build.gradle.kts`, and give `CHANGELOG.md` a section for it.
2. Merge to `main`, then push a tag: `git tag v1.2.0 origin/main && git push origin v1.2.0`.
3. GitHub tests and builds everything, and only then publishes the APK, the Flatpak and their checksums.

The APK is signed with the project's own key, stored in the repository secrets `ANDROID_KEYSTORE_BASE64`
and `ANDROID_KEYSTORE_PASSWORD`. Keep a backup of that key: without it, no update can be installed over
the published app.

## Limitations

* App data (game saves, chat databases, settings) is private to each app on Android and can't be
  read without root. Use each app's own backup (e.g. WhatsApp's chat backup, which lands in shared
  storage and *is* picked up).
* Google Play restricts the SMS, call log, all-files and "query all packages" permissions. Install
  this app directly (APK / F-Droid style), not through Play.
* Only the phone's swap is destructive, and it only happens after the PC has read the original back from the
  drive and its checksum was right.
* If a backup drive dies, phones can still restore: the PC then sends the copy on the mirror drive. Nothing has to be
  switched over. (Without a mirror drive, files on a dead drive are gone.)
* You are warned when backups stop: when a phone has no complete backup for 7 days, when a backup drive is unplugged for
  a day, when no drive can take backups, and when the mirror drive is full or unplugged for 7 days. The PC shows a pop-up
  and a banner, the admin page a list, and the phone a notification. The phone also notices by itself when it can't
  reach the PC. Change the 7 days under *Phones > This PC* (0 = never).
* Backups are checked: at every backup whether all files are still there, and in the background every file is read
  once in 30 days and compared with its checksum. The PC repairs a bad file from the mirror drive or another copy,
  otherwise the phone sends it again. *Storage > Check Now* does it right away; `check_every_days` in
  `config.json` changes the 30 days (0 = never). A file that is bad on the PC *and* gone from the phone
  can't be saved, so keep your drives healthy and use the mirror option.

## Warning

I vibecoded this shit in antigravity and claude code from my spare usage of my sub. I know basic coding but this is way out of my league and for all intents and purposes I am not responsible for whatever you do with it and whatever it does or doesnt do. I test each release few hours before releasing to you all so that I can make sure no crashes happen and the app works but I ai coded this shit so expect few bugs to slip in once in a blue moon that I missed.


To any dev who complaints about me using ai to make this app, especially if you are a stereotypical arogant foss dev here is my response : GO FUCK YOURSELF, Yall were telling anyone who had a valid issue with your app to "just fork it if you don't like it" and "If you have issues make your own app". Well fuckers, I did so stop bitching about it and get over yourself.
