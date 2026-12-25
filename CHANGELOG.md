# Changelog

What changed, which agent did it, and how far it was tested. Newest first. Agents add to
"Unreleased" before opening a pull request (see [AGENTS.md](AGENTS.md)).

## Unreleased

## 1.4.0 (2026-12-25)

Encrypted backup drives, pictures in messages, looking through a backup and getting back single files, a note when a new version is out,
and uploads that go on at once after Wi-Fi was lost.

**Tested as a whole:** updating the published 1.3.1 to the signed 1.4.0 app on an Android 16 emulator, and the server with it. The phone stayed
paired and every file was kept. After that: backup, a 4K video, messages, getting back a deleted photo from the phone and from the PC, and turning on
encryption for the earlier files. **Not tested:** a real phone, a real Linux desktop with a real graphics card and drives.

**Uploads go on at once after Wi-Fi was lost** (claude)
- When Wi-Fi dropped during an upload, the PC waited up to 5 minutes for the dead connection and refused the phone's next try
  ("upload in progress on another connection"). Now the phone's newest connection counts, and the old one is ended. Only the PC changed.

**Tested** (uploads after lost Wi-Fi)
- 3 new server tests with a connection that goes silent, also with encryption; the two about continuing fail with the old code. All server tests on Linux.
- Android 16 emulator with the unchanged phone app and the server on Linux, with encryption: Wi-Fi was cut during a 120 MB upload. The next
  backup went on at once from 24 MB (before: refused for almost 6 minutes), and the file is identical.
- **Not tested:** a real phone and Wi-Fi. On Windows, which isn't a supported server, the phone still has to wait.

**Encrypted backups** (claude)
- *Storage → Encrypt backups* (also on the admin page, and `homebound encryption on`): the backup drives then show neither the files nor
  their names. What is already backed up is converted in the background, on the mirror drive too, and back again when it is turned off.
- The key is on the PC and, locked with the password, on every drive. A new password can be set as long as the PC works.
- *Storage → Open an encrypted backup* and `homebound decrypt` get everything back with only the drive and the password.
- AES-256-GCM from the OpenSSL that Python uses; no new dependency. Format: `docs/ENCRYPTION.md`. The phone app and the protocol didn't change.

**Tested** (encrypted backups)
- 29 new server tests: a published AES-GCM example, damaged and cut-off files, a server restart in the middle of an upload, mirror and repair, versions,
  video copies, converting both ways with interruptions, lost keys, forgotten and changed passwords, and that no name or content is readable on the drives.
- Android 16 emulator with the unchanged phone app: backup, a 4K video and its small copy, a 120 MB upload that broke off and went on where it
  stopped, putting a deleted photo back, the message when the key is missing, and turning encryption off. All files identical.
- The Flatpak on GitHub: turning it on in the window, only encrypted files on the drive, `homebound decrypt`. The admin page in a browser: turning it on.
- 200,000 files in the list: looking one up takes 0.14 ms.
- **Not tested:** a real phone and real drives (USB, exFAT, a mirror), a large backup, TrueNAS, moving a drive to a second PC, getting files back with
  the desktop window (only the command was used), and changing the password or turning it off in the window and on the admin page (both only through the server tests).

**Pictures in messages** (claude)
- *Messages* on the PC shows the pictures in a conversation. A click shows one larger, and *Save* stores it in Downloads as it is on the phone.
- Send a picture, with or without a text, to one person. The phone shrinks it to what the SIM card's settings allow (at most 1 MB), turns
  it upright, leaves out place and camera details, and sends it as an MMS. The PC shows whether it was sent, and why not. *Try Again* works for pictures sent from the PC.
- New requests `sms.picture` and `mms.send` (see `docs/PROTOCOL.md`). Older phone apps answer that they can't do it yet; older PCs keep seeing "[Attachment: see the phone]".

**Tested** (pictures in messages)
- Android 16 emulator with a stand-in for the mobile network: sent, refused, no mobile data yet (sent as soon as it was there), repeated requests
  are sent once, unreadable files and senders without a number. A turned photo arrives upright and without its place, a
  transparent one on white, a GIF still moves. Android's own parser reads the messages, and Android stores them with the conversation.
  Emulators forbid picture messages, so this needed a test build that overrides that one setting.
- Server tests for both transfers; the desktop app on GitHub with a stand-in phone.
- **Not tested:** a real SIM card and network, pictures received from other people, two SIM cards, Android 8 (its own way to turn and shrink pictures).

**New versions** (claude)
- The PC asks GitHub once a day whether a newer version is out and tells the user once: pop-up and banner in the desktop app,
  the admin page, `homebound status`, and the phone (told by the PC at a backup; the phone doesn't ask GitHub itself).
- Only a link: nothing is downloaded or installed by itself. A switch turns the check off.

**Tested** (new versions)
- Server tests with a stand-in for GitHub: told once, also after a restart; half-published releases, errors and nonsense answers are
  ignored; the request holds only the app's name. One real question to GitHub found 1.3.1.
- Android 16 emulator: notification and card appear once the PC knows a newer version, both open the page, and they are gone after an
  update. The admin page in a browser: notice, link, switch.
- The Flatpak on GitHub: banner, button, `homebound status`, and that the banner stays when the page can't be opened.
- **Not tested:** on a real Linux desktop: the pop-up, opening the page, and the message when there is no browser.

**Look through a backup and get back single files** (claude)
- Phone: "Choose single files…" when restoring: folders, search, small pictures, and a filter for what was deleted from the phone.
- Desktop app: a folder button next to each phone opens its backup. Save a copy in Downloads or put a file back on the phone.
- Files are checked before they are handed out, so a damaged copy is never restored; the mirror drive is used if it has a good one.
- The PC and the phone both need this version.

**Tested** (looking through a backup)
- Android 16 emulator against the real server: folders, search, the filter, small and large pictures (also turned ones), a
  folder with 700 files. A deleted photo, a text file and a video (as its small copy) came back with the right content, the photo with its
  old date, and the next backup sent nothing again. A photo put back from the PC arrived identical, and only once.
- The Flatpak on GitHub with a stand-in phone: search, save a copy, put a file back.
- 100,000 files in one backup: a folder opens in about half a second.
- In two early emulator runs the app froze or vanished right after the restore list opened, while the Play Store was updating itself and
  memory was short. It didn't happen again in the four runs after that; the cause isn't known.
- **Not tested:** real phones, an SD card, another phone's backup, and pictures such as HEIC.

**Calendar backup and restore** (claude)
- With at least one event in the calendar, every backup stored a new copy of it on the PC, even when nothing had changed.
- A restored calendar brought back dates that had been deleted from a repeating event, and showed changed dates twice.
- Texts with a backslash before an "n" were garbled by a restore.
- Restoring a backup that already contained a restored calendar would have made a "(restored) (restored)" one next to it.

**Tested**
- Android 16 emulator against the real server, with a weekly event that had one date deleted: a second backup stored nothing new,
  the deleted date stayed deleted after a restore, and restoring again duplicated nothing. Commas and semicolons came back right.
- The published 1.3.1 APK, installed over 1.3.0: still paired, nothing sent twice.
- **Not tested:** the backslash fix, changed (not deleted) dates, all-day events, and real calendars such as Google's.

## 1.3.1 (2026-12-24)

By claude. Fixes three bugs in restoring to a phone, found right after 1.3.0 was published. Everything else is the same as
in [1.3.0](https://github.com/paralelreverse/homebound/releases/tag/v1.3.0).

**Fixed** (claude)
- Phone: picture messages from one person could be restored as a group conversation with that person and the user's own number.
- Phone: of several picture messages that arrived in the same second, only one was restored.
- Phone: starting an interrupted restore again saved a photo or file a second time if another file already had its name.
- Phone: files on an SD card that can't be read at the moment are no longer reported as deleted.

**Tested**
- Android 16 emulator against the real server, with prepared messages: one person stays one person, whether or not the message
  lists the user's own number; groups stay groups; both messages from the same second are there. A second restore added
  nothing, neither messages nor the photo whose name was taken, and the phone's own photo with that name was untouched.
- **Not tested:** real phones, messages from other makers' phones, and the SD card change.

## 1.3.0 (2026-12-24)

By claude. 1.2.0 was never published, so this is also the first download with the new name and the phone link: messages,
notifications, calls, files, clipboard, music and "find my phone" on the PC (see 1.2.0 below).

**Fixed after reading all new code once more** (claude)
- Phone: a video that was edited or deleted while its small copy was being downloaded would have been overwritten by it.
- Phone: when the connection broke right after a video was swapped, the PC never learned that it was, and threw its small copy away.
- Phone: files that a backup leaves out, such as hidden ones after switching them off, were reported as deleted.
- Phone: a picture message could be missing when paging back through a conversation. After one of several problems was
  solved, the warning about the others disappeared.
- PC: text typed in one conversation stayed in the field when another was opened, and could be sent to the wrong person.
- PC: with two phones paired, choosing the other one left the first one's conversation and folder on screen.
- PC: two numbers with the same last seven digits counted as the same person.
- PC: a file the phone stopped fetching was shown as "being sent" forever, and an interrupted backup as "Backing up now".
  A phone that left during a transfer was logged as a server error.
- PC: "Your phone is ringing" was shown even when the phone had refused.

**Tested**
- 3 new server tests; all 66 pass. The desktop test types a text, opens another conversation, presses Enter there (nothing
  is sent), and finds the text again in the first one.
- Android 16 emulator against the real server: a 4K video edited during the download stayed as it was; a swap the PC didn't
  hear of was reported at the next backup; a hidden file wasn't reported as deleted, a really deleted photo was.
- **Not tested:** real phones, choosing between two phones on a real desktop, and the changed warning after one of several
  problems is solved.

**Safe group messages** (claude)
- A group message looked like a conversation with one of its members, and a reply went only to that person. The PC now shows
  everybody in the group and who wrote each message. It doesn't send replies to a group, and says why.
- "Write to One…" opens the conversation with one member alone.
- A conversation whose last message was a picture message sent from the phone could show the user's own number, so a reply
  from the PC went to the user.

**Tested**
- The desktop test opens a group, types there (nothing is sent) and opens the list of members.
- Android 16 emulator against the real server, with a group and a contact put into its messages: members, senders, and a
  text to one member that stays out of the group. Repeated with a test build that can't read Android's list of members.
- **Not tested:** real phones, a group message that really arrived, Samsung's and other makers' message tables. Where the
  list of members can't be read, the user's own number may be shown as a member.

**Recognise a phone that is paired again** (claude)
- After reinstalling the app, or after "Unpair", the PC took the same phone for a new one and stored everything a second time.
  Now its backup continues in the same folder. "Unpair" on the PC sets the list of its files aside instead of deleting it.
- Files deleted on the phone while the app wasn't installed are marked as deleted, so a restore doesn't bring them back.
- Files whose drive was removed from the list meanwhile are sent again, unless another drive has a copy.
- Pairing again by scanning the code, without unpairing in the app first, left older files out of the new backup.
- Phones that are already paired are recognised once the updated app has made a backup. Double backups from before stay.

**Tested**
- 9 new server tests (`linux/tests/test_pairing.py`), also inside the Flatpak; the desktop test pairs the same phone twice.
- A database of the version before, with 200,000 files added: it opens, and unpairing and pairing again keep every entry
  (with that many files, pairing again takes about 12 seconds).
- Android 16 emulator against the real server: updating the app, reinstalling it with one photo deleted and one new, then
  "Unpair" on the PC and scanning again. Each time one phone, one folder, only the new photo sent, the deleted one marked.
- **Not tested:** real phones, an app signed with another key (Android then gives it another id), work profiles,
  phones with several users. Videos already replaced by their small copy are covered by a server test only.

**Honest status of text messages** (claude)
- A text sent from the PC was shown as sent although the phone had no signal. The phone now waits for the mobile network's
  answer, and the PC shows "Sending…", "Sent", or "Not sent" with the reason and a "Try Again" button.
- If a text fails while another window is in front, the PC shows a pop-up. If the PC is asleep or gone by then, the phone does.
- Pressing Send again after the phone's answer got lost no longer sends the text twice.
- Drafts on the phone are no longer shown as sent messages, and picture messages that failed are marked.
- Removed the finished task `mirror-errors` (done with the warnings below).

**Tested**
- 1 new server test. The desktop test sends a text that fails, looks at "Sending…" and "Not sent", and presses "Try Again".
- Android 16 emulator against the real server: a short and a long text sent, the same request twice (sent once), airplane
  mode ("Not sent" with the reason), trying again after it, and a text that fails while the PC is asleep or its app is
  closed (the phone shows a notification).
- **Not tested:** a phone without signal (the emulator's network takes every text; airplane mode takes the same way
  through the app), real phones and networks, dual SIM, "Not confirmed" (no answer for 10 minutes), failed picture
  messages, hiding drafts, the PC's pop-up on a real desktop.

**Warnings when backups stop** (claude)
- The PC warns (pop-up, banner, "Needs attention" on the Phones and Storage pages, admin page, `homebound status`) when a phone
  has no complete backup for 7 days, a backup drive is unplugged for a day, no drive can take backups, the drives are
  almost full, or the mirror drive is full, doesn't take files, or is unplugged for 7 days. Reminder once a week. Not right
  after the PC starts or wakes up, so coming home from a holiday doesn't cause one.
- The phone warns by itself after 7 days without a backup, also when it isn't at home, and shows the PC's drive problems.
- Failed and interrupted backups no longer count as the last complete one.
- A phone that may not read its files said "Everything is backed up". Now it says that photos and files are left out.
- "Mirror drive is full" no longer stays in the mirror's status after there is room again.

**Tested**
- 12 new server tests (`linux/tests/test_alerts.py`), also inside the Flatpak; the window test checks the banner and the list.
- Android 16 emulator against the real server: a full drive, nine days without the PC (clock moved forward, app reopened),
  and no access to files each gave the right notification. The first two went away after the next good backup.
- **Not tested:** real phones, days that really pass (some phone makers stop background jobs), the PC's pop-up on a real
  desktop, drives that are really unplugged or full.

**Restore from the mirror drive** (claude)
- Before, a restore failed when the main drive was dead or unplugged, although the mirror drive had every file.
- The PC now sends another copy (mirror drive first, then any other drive) when the main one can't be used. The phone
  checks every file; when one is wrong it asks again, and the PC reads its copies completely and repairs the bad one.
- A drive that fails in the middle of a file no longer stops the restore at the same spot again and again.
- When the PC's small copy of a video is lost or damaged, the phone takes the 4K original instead.
- One lost list (messages, calls, contacts, calendar, apps) no longer stops the whole restore, and the phone's activity
  log says why a file couldn't be restored.

**Tested**
- 4 new server tests (`linux/tests/test_check.py`): dead drive, missing or damaged main copy, no good copy left, and a drive
  that fails in the middle of a file.
- Android 16 emulator against the real server: with the main drive gone, deleted photos came back identical from the
  mirror drive. With the drive back, a photo with a single flipped bit and a video whose small copy was damaged were
  restored correctly (the video as its 4K original), and the PC repaired the photo.
- **Not tested:** real phones, really failing drives, restoring messages, calls, contacts or apps from the mirror drive.

**Backups check themselves** (claude)
- Before, the phone said "Everything is backed up" although a file had been deleted or damaged on the PC, and the PC
  offered the small copy of a 4K video although its original was gone.
- At every backup the PC now looks whether all files of that phone are there. In the background it reads every file
  once in 30 days and compares its SHA-256: slowly, and never while a phone is backing up. New file: `linux/homebound/check.py`.
- A bad file is repaired from the mirror drive or a duplicate, otherwise the phone sends it again. A damaged file is
  moved to `.damaged`, never deleted. The mirror drive's copies are checked too, so a new, empty mirror drive is
  filled again.
- A phone only gets the small copy of a video after the PC has read the original back from the drive. This also
  protects phones that still run an older version of the app.
- *Storage > Backup check* in the desktop app and on the admin page, with a "Check now" button.
- Phone app: "Last backup: 0 minutes ago" no longer stands still while the app is open. A file whose content didn't match
  its remembered checksum is read again at the next backup, instead of failing every time. A fully downloaded small copy from
  an interrupted run no longer blocks the video swap.

**Tested**
- 16 new server tests (`linux/tests/test_check.py`), also inside the Flatpak; the window test presses "Check Now".
- Android 16 emulator against the real server: a deleted photo and one with a single flipped bit were sent again and
  are identical afterwards. A 4K original that went bad just before the swap: the phone kept its own, sent it again at the
  next backup, and only then took the small copy.
- **Not tested:** real phones, really failing drives, how long a check takes on terabytes.

## 1.2.0 (2026-12-23)

By claude.

**Added**
- Phone link: what KDE Connect is used for, inside this app and over the pairing it already has. Text messages,
  notifications with replies and buttons, calls, files both ways, clipboard, links, music, battery, the headphones and
  watches connected to the phone, and "find my phone". Described in `docs/PROTOCOL.md`. Written from scratch; no KDE Connect code is included.
- Desktop app: a sidebar, the pages Overview, Messages, Notifications and Files, pop-ups for the phone's
  notifications (can be switched off per app), and dropping files on the window to send them.
- Phone app: "Send to PC" in Android's share menu.

**Changed**
- New name: Proto-link. The ids, the `homebound` command, `homebound://` links and the folders on backup drives
  keep the old name, so existing pairings and backups go on working.
- The phone also reacts to joining Wi-Fi when automatic backups are off but the phone link is on.

**Tested**
- 12 new server tests (`linux/tests/test_link.py`).
- Android 16 emulator against the real server: pairing, connecting by itself, reconnecting after losing Wi-Fi,
  incoming and outgoing SMS, answering, pressing buttons on and dismissing notifications, an incoming call with
  silencing (the ringtone comes back afterwards), 30 MB and 20 MB files byte-identical, clipboard and sharing both ways. Texts, answers, files, clipboard and ringing also with
  the phone locked by a PIN and its screen off.
- The desktop app on a virtual screen with a stand-in phone (`linux/tests/gui_smoke.sh`, `fake_phone.py`).

## 1.1.0 (2026-12-10)

All by claude, and the first version published on GitHub. Git was added late, so 1.0.0 and most of 1.1.0
share the first commit (`328543b`) and this list is the only record of those steps.

**Added**
- Restore a backup onto a new phone: photos, videos (4K or the 1080p copy), music, files, messages,
  call log, contacts, calendar and apps. Another phone's backup needs permission given on the PC.
- The PC keeps the 1080p copies for that (`transcode.keep_small_copies`).
- Browser admin page over HTTPS (`homebound serve --web`, port 47802).
- TrueNAS / Docker packaging in `truenas/`.
- CLI: `pair --restore`, `allow-restore`, `set-password`.
- Alpha and liability notice that has to be accepted before first use, in the phone app, the desktop app
  and the admin page. `homebound serve` prints it.
- GitHub Actions: test and build every pull request, and publish a signed APK and the Flatpak for
  version tags.
- The AI disclosure in `README.md`, word for word the one from Fossistant.
- `AGENTS.md`, `CLAUDE.md`, `TASKS.md`, this changelog and `tools/agents.py`, so Claude and Antigravity
  can work side by side.

**Fixed while testing**
- Restore left out files that had been deleted on the old phone. They are now an option.
- A 1080p copy already on the phone wasn't recognised when the PC no longer had its own copy, so the
  4K original would have been downloaded next to it.
- The messages step never started, because `getDefaultSmsPackage()` returned null although Homebound
  held the SMS role. On Android 10+ `RoleManager` is asked instead.
- App backup included updated system apps (Play services, Chrome). Now only apps the user installed.
- The server could reset a connection on Windows when it answered with an error before reading the
  request body.
- The mirror drive ignored the "keep free" setting and always stopped at 1 GB free. It now uses the same
  limit as the other drives. Found by running the server tests inside the Flatpak.
- Desktop app: pop-up messages treated "&" in phone and folder names as formatting.
- The release APK crashed on start, because code shrinking removed something WorkManager needs. Shrinking
  is off now, so the published app runs the same code that was tested.

**Tested**
- The 9 server tests in `linux/tests/test_e2e.py`.
- Android 16 emulator against the real server: files came back byte-identical with their dates, call
  log, SMS and one MMS (from a hand-made test file), and the next backup sent nothing.
- The signed release APK, as built by GitHub, on the same emulator: the notice comes first (also when opened
  from a pairing link) and only once, then pairing and a first backup work. It installs over an earlier build.
- The notice on the admin page in a browser.
- The Flatpak on GitHub's Ubuntu machines: all server tests pass inside it, and the desktop app opens on a
  virtual screen, where the notice is declined and accepted and a pairing code is shown
  (`linux/tests/gui_smoke.sh`).

**Not tested**: see [TASKS.md](TASKS.md).

## 1.0.0 (2026-12-10)

By claude. First version.

- Backup server with several drives, per-category locations, overflow, mirroring, file versions, resumable
  uploads and SHA-256 checks; certificate pinned through the pairing QR code.
- GTK 4 desktop app and Flatpak manifest.
- Android app that backs up when the phone joins the home Wi-Fi and only sends what's new.
- 4K to 1080p conversion on the GPU, swapped in on the phone once the original is safe on the PC.
- Tested: server tests, and backup, 4K swap and Wi-Fi trigger on an Android 16 emulator.
