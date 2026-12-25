# Encrypted backups

Optional, off by default. Turned on under *Storage*, on the admin page, or with `homebound encryption on`.
The code is in `linux/homebound/crypt.py` (format, keys, export) and `seal.py` (converting what is already there).

## What it protects

| Somebody has… | They can read |
|---|---|
| a backup drive (lost, stolen, sold, sent in for repair) | nothing but the facts listed below |
| a backup drive and the password | everything |
| this PC, with your account unlocked, or its unencrypted system disk | everything: the PC keeps the key, because phones back up when nobody is there to type a password |

What a drive still shows: the name of each phone's folder, how many files there are, how large each one is (almost exactly)
and when it was written. Not the content, file names, folders, or the dates of the pictures.

* Files that were backed up **before** encryption was turned on are replaced by encrypted ones and then deleted. As with any
  deleted file, special tools may still find parts of them on the drive until the space is used again. For a drive that was
  never readable, turn encryption on before the first backup.
* The list of backed-up files, messages for the activity page and similar data are on the PC, not on the backup drives.
  Encrypt the PC's own disk to protect those.
* With the settings folder (`/config` in Docker) on the same disks as the backups, somebody who takes the disks has the key too.

## Password and key

The files are encrypted with a random key, not with the password. The key is stored

* on the PC, in `backup-key.json` in the data folder (`~/.var/app/io.github.homebound.Homebound/data/homebound/` for the
  Flatpak, `/config/data/` in Docker), readable only for its owner, and
* on every backup drive, locked with the password, in `.homebound-key.json` and once more in
  `Encrypted backup - READ ME.txt`.

So a new password doesn't mean encrypting everything again, and while the PC works, a forgotten password can be replaced
there. **When the PC is gone and the password is forgotten, nobody can open the backup.** A drive that isn't
connected while the password is changed keeps the old one until it is connected again.

## Getting the files back without the PC

*Storage → Open an encrypted backup* in the desktop app on any PC, or

```sh
homebound decrypt /media/me/BackupDrive ~/Restored
```

This needs only the drive and the password. It writes readable copies with their names and dates and changes nothing on the
drive. Older versions of changed files go to `.versions`. A file that was moved on the phone may appear under its earlier name.

## Format

For anybody who wants to write another program for it. All numbers are big-endian, all encryption is AES-256-GCM with a
12-byte nonce in front of the encrypted data and the 16-byte tag after it.

**Key file.** JSON: `{"format": 1, "keys": [{"id", "kdf": "scrypt", "n", "r", "p", "salt", "key"}]}`; `salt` and `key` are base64,
`id` is hex. In the README the JSON starts at the first `{`.
`scrypt(password as UTF-8 in Unicode form NFC, salt, n, r, p, 32 bytes)` opens `key` (additional data: `key` + the 8 bytes of `id`),
which gives the 32-byte key of the backup.

**Files** end with `.protolink`:

| Bytes | |
|---|---|
| 0–7 | `PLNKENC1` |
| 8–15 | id of the key |
| 16–47 | id of the file, random |
| 48–4095 | the details, encrypted: JSON, filled up with spaces. Additional data: bytes 0–47 |
| from 4096 | the content, encrypted in pieces of 262,144 bytes (the last one is shorter). Additional data: number of the piece (8 bytes, from 0) + one byte, `1` for the last piece and `0` for the others. An empty file has one empty piece |

The details are encrypted with `HMAC-SHA256(key, "header" + id of the file)`, the content with
`HMAC-SHA256(key, "content" + id of the file)`. Details: `path` (as it would be stored without encryption), `mtime`, `size`, `sha256` (of
the content), `saved` (time of the backup), and `snapshot` for exports such as messages.

The names of the files on the drive are the first 32 hex digits of `HMAC-SHA256(HMAC-SHA256(key, "names"), path)`. They
aren't needed for reading.
