# Proto-link on TrueNAS SCALE

This runs the Proto-link backup server as a TrueNAS app (a Docker container). It has no desktop
window. Instead it has a **browser admin page** at `https://<nas-address>:47802` where you pair
phones, choose datasets, and watch backups and video conversions.

Works on TrueNAS SCALE 24.10 ("Electric Eel") or newer, where apps are Docker containers. The same
files also work with plain `docker compose` on any Linux server.

> Not yet tested on a real TrueNAS box. The server code is the same one the Linux tests and the
> Android emulator test run against; only the container packaging here is new.

## 1. Create datasets

In **Datasets**, create:

| Dataset (example) | For |
|---|---|
| `tank/apps/homebound` | settings, database, TLS key (a few MB) |
| `tank/phone-backup` | the backups |
| `archive/phone-backup` | optional: a second pool, for overflow or a mirror |

For each one: **Edit Permissions**, set owner user **apps** and group **apps** (uid/gid 568), with
read/write/execute for the owner, and apply recursively. The container runs as that user, never as root.

## 2. Build the image on the NAS

TrueNAS doesn't ship this image, so you build it once (and again after updating Proto-link).
In **System › Shell** (or over SSH as an admin user):

```sh
cd /mnt/tank/apps/homebound            # any dataset is fine
git clone <this repository> src        # or copy the repository folder there
cd src
sudo docker build -t homebound:1.4.0 -f truenas/Dockerfile .
```

It's based on Debian 13 with ffmpeg 7 and the Intel/AMD VA-API drivers. If you'd rather build on
another machine:

```sh
docker build -t homebound:1.4.0 -f truenas/Dockerfile .
docker save homebound:1.4.0 | ssh admin@nas sudo docker load
```

## 3. Install the app

1. **Apps › Discover Apps › ⋮ (top right) › Install via YAML**.
2. Name it `homebound` and paste [`docker-compose.yml`](docker-compose.yml).
3. Edit the lines marked `EDIT`:
   * `HOMEBOUND_ADMIN_PASSWORD`: the admin page password (at least 8 characters). The example value
     is refused on purpose.
   * the `volumes:` paths: your datasets from step 1. The left side is the NAS path, the right side
     stays as it is. Remove the second backup line if you have only one pool.
   * `TZ`: your time zone.
4. **GPU** (optional, for the 4K → 1080p conversion):
   * **Intel / AMD**: keep `devices: /dev/dri`. Check the group that owns the render node with
     `stat -c %g /dev/dri/renderD128` in the shell and put that number in `group_add`.
   * **NVIDIA**: in **Apps › Configuration › Settings** tick *Install NVIDIA Drivers*, then
     uncomment the two `NVIDIA_` lines and the `deploy:` block, and remove `devices: /dev/dri`.
   * **No GPU**: remove `devices` and `group_add`. Conversion then runs on the CPU (slower, works fine).
5. Save. The app starts and its log shows `Admin page: https://<address>:47802/`.

Host networking is required: phones find the server with a LAN broadcast (UDP 47801), and the
pairing code must contain the NAS's real address. If another app already uses ports 47800–47802,
change `port`, `discovery_port` or `web_admin.port` in `config.json` in the settings dataset and restart the app.

## 4. Use it

Open `https://<nas-address>:47802` and sign in as **admin** with your password. The browser warns
about the certificate because it's self-signed: that's expected. Phones don't depend on it, they pin
the certificate's fingerprint when pairing.

* **Phones › Pair a phone** shows a QR code. Scan it with the Proto-link app on the phone.
  Tick *This is a new phone that should restore another phone's backup* first if that's the plan.
  (Or later: the phone's *May restore other phones' backups* switch.)
* **Storage**: the datasets from `HOMEBOUND_LOCATIONS` are already added. Choose which one stores
  which kind of data, or pick a mirror.
* **Encryption** (under *Storage*): encrypts what is stored on the backup datasets. The key is kept in `/config`, so this only
  protects disks that are stolen, sold or sent in for repair if the settings dataset is on *another* pool. With everything
  on one pool, use the encryption of TrueNAS (ZFS) for that instead. Files come back without the server with
  `homebound decrypt`, see the main README. To run it in the container:
  `docker exec -it homebound python3 -m homebound decrypt <backup folder> <folder for the files>`.
* **Videos**: GPU detection, quality, and the conversion queue.
* **Activity**: what happened, newest first.

Backups land in `<dataset>/PhoneBackup/<phone name>/` exactly as on a Linux PC (see the main README).
A periodic snapshot task on the backup dataset is a good idea: it protects against mistakes and
ransomware on the phone.

## Updating

Pull the new version, build the image again with the new tag, change `image:` in the app's YAML
(**Apps › homebound › Edit**) and save. Settings, pairing and backups live in the datasets and are kept.

## Without TrueNAS

```sh
docker build -t homebound:1.4.0 -f truenas/Dockerfile .
# edit truenas/docker-compose.yml (paths, password), then:
docker compose -f truenas/docker-compose.yml up -d
```

The CLI works inside the container too, e.g.
`docker exec -it homebound python3 -m homebound status` or `... allow-restore "Pixel 9"`.
