# Open tasks

Work nobody has finished yet. To see what is being worked on **right now**, run
`python tools/agents.py status`. To take a task, use the `start` command in [AGENTS.md](AGENTS.md);
don't mark it here. Remove a task in the same pull request that finishes it.

## Never tested

- [ ] `docker-image`: build the image from `truenas/Dockerfile` and start it with the compose file.
- [ ] `truenas-install`: install on a real TrueNAS SCALE box by following `truenas/README.md`, with GPU.
- [ ] `flatpak-desktop`: use the Flatpak on a real Linux desktop: adding a drive with the folder picker,
      pairing a phone, running in the background, starting at login, notifications, "Restore others" and the
      new-phone checkbox. GitHub only checks that it builds, opens and shows a pairing code.
- [ ] `gpu-encoding`: 4K to 1080p with VA-API and NVENC on real hardware (tests used the CPU).
- [ ] `real-phone`: backup and restore on real phones, including a restore onto a *second* phone. The
      emulator only restored its own backup; two phones are covered by the server tests alone.
- [ ] `restore-contacts-calendar`: restore with real contacts and a real calendar (Google, all-day events,
      changed dates). The emulator only had a simple local calendar.
- [ ] `app-reinstall`: finish one app reinstall. The emulator test was cancelled at Google Play
      Protect's prompt, and apps with split APKs were never tried.

- [ ] `link-real-phone`: the phone link on real phones: staying connected for days, battery use, other makers'
      battery savers, dual SIM, the messages of Samsung phones, music, a text sent without signal.
- [ ] `link-desktop`: pop-ups, the clipboard and files on a real Wayland desktop.

- [ ] `encryption-real-drives`: turn on encryption for a large backup on real drives (USB, exFAT, a mirror) and open one on another PC.

## Improvements

- [ ] `link-mount`: show the phone as a drive in the file manager.
- [ ] `link-remote`: use the phone as touchpad, keyboard and remote for the PC's music.
- [ ] `link-group-answer`: answer a group from the PC (an MMS to several people; `MmsPdu.kt` builds one for one person).
- [ ] `link-mms-more`: videos and voice messages in conversations; add a picture by pasting it or dropping it on the conversation.
- [ ] `gadgetbridge`: watches and bands (steps, heart rate, battery) on the PC. The user's idea. Gadgetbridge is
      AGPL-3.0 and very large: start by reading its exported data next to it, not by merging its code.

- [ ] `app-retry`: an app whose reinstall is cancelled can only be retried by restoring Apps again,
      because its APK is deleted (`AppReinstaller.kt`).
- [ ] `dead-drive`: after a backup drive died for good, its files exist only on the mirror drive, and nothing copies them to
      a replacement drive. Add "Replace this drive": copy everything back, or make the mirror the main drive.
- [ ] `mirror-small-copies`: the 1080p copies aren't mirrored. If the main drive dies, a restore gets the 4K originals.
- [ ] `warn-by-email`: a server without a screen can only warn on its admin page, in its log and on the phones.
- [ ] `check-versions`: the backup check doesn't look at old versions (`.versions`) and the 1080p copies.
- [ ] `check-dismiss`: a file that is lost on the PC and on the phone stays in the warning for good. Add "forget these".
- [ ] `browse-admin-page`: look through a backup on the admin page too (TrueNAS has no desktop app; the phone can do it).
- [ ] `restore-old-version`: get back an older version of a changed file (`.versions`); browsing only shows the newest.
- [ ] `browse-pc-pictures`: small pictures in the desktop app's backup window, as on the phone.
- [ ] `upload-after-lost-wifi`: when Wi-Fi drops without a goodbye during an upload, the PC holds the file for up to 5 minutes and refuses the
  phone's next try ("upload in progress on another connection"). The newest connection should win. Nothing is lost, it only delays the backup.
- [ ] `encryption-moved-names`: a file that was moved on the phone is stored once, so `homebound decrypt` only knows its earlier name.
- [ ] `gtk-keep-copies`: the desktop app has no switch for keeping the 1080p copies; only the admin page has.

## For the user to decide

- [ ] `license`: the project files say GPL-3.0-or-later, but there is no `LICENSE` file. Confirm the licence, then add it.
