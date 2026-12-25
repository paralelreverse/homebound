"""Command line interface (also used for headless servers without a desktop)."""

from __future__ import annotations

import argparse
import getpass
import os
import signal
import sys
import threading
import time

from . import ALPHA_TEXT, ALPHA_TITLE, APP_NAME, CATEGORIES, VERSION


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1000
    return str(n)


def _when(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "never"


def print_qr(text: str) -> None:
    try:
        import segno
        segno.make(text, error="m").terminal(compact=True)
    except ImportError:
        print("(install the 'segno' Python package to show a QR code here)")


def cmd_serve(core, args) -> int:
    core.events.listeners.append(lambda ts, lvl, dev, msg: print(f"{_when(ts)} [{lvl}] {msg}", flush=True))
    print("\n".join((ALPHA_TITLE, *ALPHA_TEXT, "")), flush=True)
    from .web import check_password, set_password
    pw = os.environ.get("HOMEBOUND_ADMIN_PASSWORD")
    if pw == "change-me-please":
        print("HOMEBOUND_ADMIN_PASSWORD still has the example value: the admin page stays off until "
              "you set a real password.", flush=True)
        pw = None
    if pw and not check_password(pw, (core.config.get("web_admin") or {}).get("password_hash")):
        set_password(core, pw)  # containers: the password comes from the environment
    if args.web or pw:
        core.config.update(lambda d: d["web_admin"].update(enabled=True))
    for env, key in (("HOMEBOUND_SERVER_NAME", "server_name"),):
        if os.environ.get(env):
            core.config.update(lambda d: d.__setitem__(key, os.environ[env]))
    for path in filter(None, os.environ.get("HOMEBOUND_LOCATIONS", "").split(":")):
        _ensure_location(core, path)
    core.start()
    if not core.server_state["running"]:
        return 1
    if not core.config.get("locations"):
        print("WARNING: no backup location configured yet. Run:\n"
              "  homebound add-location /path/to/drive/folder", flush=True)
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *a: stop.set())
    signal.signal(signal.SIGTERM, lambda *a: stop.set())
    while not stop.wait(1):
        pass
    core.stop()
    return 0


def _ensure_location(core, path: str) -> None:
    """Add a location given in the environment (e.g. a TrueNAS dataset) unless it is already there."""
    from pathlib import Path
    from .storage import StorageError
    resolved = str(Path(path).resolve())
    if any(str(Path(l["path"]).resolve()) == resolved for l in core.storage.locations()):
        return
    try:
        core.storage.add_location(path, Path(path).name)
    except StorageError as e:
        print(f"Could not add backup location {path}: {e}", flush=True)


def cmd_pair(core, args) -> int:
    p = core.create_pairing(restore=args.restore)
    print(f"Scan this with the {APP_NAME} app on your phone (valid for 10 minutes):\n")
    print_qr(p["uri"])
    print("\nOr paste this pairing code into the app:\n")
    print(p["uri"])
    print(f"\nServer fingerprint: {core.fingerprint}")
    if args.restore:
        print("This phone will also be allowed to restore other phones' backups.")
    return 0


def cmd_allow_restore(core, args) -> int:
    match = [d for d in core.list_devices() if args.phone in (d["id"], d["name"])]
    if len(match) != 1:
        print("Unknown phone. Use the name or id shown by: homebound status")
        return 2
    core.set_restore_access(match[0]["id"], not args.off)
    print(f"{match[0]['name']} {'may no longer' if args.off else 'may now'} restore other phones' backups.")
    return 0


def cmd_set_password(core, args) -> int:
    from .web import set_password
    pw = os.environ.get("HOMEBOUND_ADMIN_PASSWORD") if args.from_env else None
    if not pw:
        pw = getpass.getpass("New admin page password: ")
        if pw != getpass.getpass("Repeat: "):
            print("The passwords don't match.")
            return 2
    try:
        set_password(core, pw)
    except ValueError as e:
        print(e)
        return 2
    port = (core.config.get("web_admin") or {}).get("port", 47802)
    print(f"Admin page enabled. Restart the server, then open https://<this-computer>:{port}/ (user: admin).")
    return 0


def _backup_password(repeat: bool) -> str:
    pw = os.environ.get("HOMEBOUND_BACKUP_PASSWORD")
    if not pw:
        pw = getpass.getpass("Password of the encrypted backup: ")
        if repeat and pw != getpass.getpass("Repeat: "):
            from .storage import StorageError
            raise StorageError("The passwords don't match.")
    return pw


def cmd_encryption(core, args) -> int:
    vault = core.vault
    if args.what == "on":
        how = vault.turn_on(_backup_password(True))
        print("The backup is encrypted from now on" + (", with the key that is already on the drive." if how == "continued"
                                                        else "."))
        print("While the server runs, it also encrypts what is already backed up.\n"
              "Keep the password in a safe place: if this computer is lost too, nobody can open the backup without it.")
    elif args.what == "off":
        vault.turn_off()
        print("New files aren't encrypted any more. While the server runs, it also decrypts the others.")
    elif args.what == "password":
        vault.unlock(_backup_password(False)) if vault.status()["locked"] else vault.change_password(_backup_password(True))
        print("Done.")
    else:
        print(vault.status()["summary"])
    return 0


def cmd_decrypt(_core, args) -> int:
    """Needs only the drive and the password, not this computer's settings."""
    from pathlib import Path

    from .crypt import export, export_summary, find_backup
    find_backup(Path(args.folder))
    last = [0.0]

    def progress(done, total, name):
        if sys.stdout.isatty() and time.time() - last[0] > 0.5:
            last[0] = time.time()
            print(f"\r{_human(done)} of {_human(total)}  ", end="", flush=True)
    r = export(Path(args.folder), Path(args.destination), _backup_password(False), progress)
    print("\n" * sys.stdout.isatty() + export_summary(r))
    return 1 if r["failed"] or r["other_password"] else 0


def cmd_status(core, args) -> int:
    print(f"{APP_NAME} {VERSION} - server '{core.config.get('server_name')}' port {core.config.get('port')}")
    print(f"Certificate fingerprint: {core.fingerprint}\n")
    if core.updates.available():
        print(f"{APP_NAME} {core.updates.available()} is out: {core.updates.page()}\n")
    alerts = core.alerts.last_known()
    if alerts:
        print("Needs attention:")
        for a in alerts:
            print(f"  ! {a['title']}. {a['text']}")
        print()
    print("Backup locations:")
    for st in core.storage.all_status():
        state = f"{_human(st['free'])} free of {_human(st['total'])}" if st["online"] else f"OFFLINE - {st['reason']}"
        print(f"  [{st['id']}] {st['label']}: {st['path']}  ({state})")
    if not core.config.get("locations"):
        print("  (none - add one with: homebound add-location PATH)")
    assign = core.config.get("category_locations", {})
    print("\nCategory -> location:", ", ".join(f"{k}={assign.get(k, 'auto')}" for k in CATEGORIES))
    print(f"Mirror: {core.config.get('mirror_location') or 'off'}")
    print(f"Encryption: {core.vault.status()['summary']}")
    print("\nPaired phones:")
    for d in core.list_devices():
        print(f"  {d['name']} [{d['id']}] ({d['model']}): {d['files']} files, {_human(d['bytes'])}, "
              f"last backup {_when(d['last_backup_finished'])}"
              + (", may restore other phones" if d.get("restore_access") else ""))
    if not core.list_devices():
        print("  (none - run: homebound pair)")
    return 0


def cmd_add_location(core, args) -> int:
    loc = core.storage.add_location(args.path, args.label)
    print(f"Added location {loc['id']}: {loc['path']}")
    return 0


def cmd_remove_location(core, args) -> int:
    core.storage.remove_location(args.id)
    print("Removed (files on the drive were not touched).")
    return 0


def cmd_assign(core, args) -> int:
    if args.category not in CATEGORIES:
        print(f"Unknown category. Choose from: {', '.join(CATEGORIES)}")
        return 2
    if args.location != "auto" and not core.storage.location(args.location):
        print("Unknown location id (see: homebound status)")
        return 2

    def fn(d):
        if args.location == "auto":
            d["category_locations"].pop(args.category, None)
        else:
            d["category_locations"][args.category] = args.location
    core.config.update(fn)
    return 0


def cmd_mirror(core, args) -> int:
    value = None if args.location in ("none", "off") else args.location
    if value and not core.storage.location(value):
        print("Unknown location id (see: homebound status)")
        return 2
    core.config.update(lambda d: d.__setitem__("mirror_location", value))
    return 0


def cmd_encoders(core, args) -> int:
    caps = core.transcoder.detect(force=True)
    print(f"ffmpeg: {caps.get('ffmpeg')}  {caps.get('version')}")
    print(f"VA-API (AMD/Intel): {caps.get('vaapi') or 'not available'} device={caps.get('vaapi_device')}")
    print(f"NVENC (NVIDIA):     {caps.get('nvenc') or 'not available'} scale_cuda={caps.get('scale_cuda')}")
    print(f"CPU:                {caps.get('cpu')}")
    if caps.get("error"):
        print("Error:", caps["error"])
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="homebound", description=f"{APP_NAME} - phone backup server")
    p.add_argument("--version", action="version", version=f"{APP_NAME} {VERSION}")
    sub = p.add_subparsers(dest="cmd")
    sv = sub.add_parser("serve", help="run the backup server without a window (headless)")
    sv.add_argument("--web", action="store_true", help="also serve the browser admin page")
    pr = sub.add_parser("pair", help="show a pairing QR code for a new phone")
    pr.add_argument("--restore", action="store_true",
                    help="the new phone may also restore other phones' backups (replacement phone)")
    ar = sub.add_parser("allow-restore", help="let a phone restore other phones' backups")
    ar.add_argument("phone", help="phone name or id")
    ar.add_argument("--off", action="store_true", help="take the permission away again")
    sp = sub.add_parser("set-password", help="set the password of the browser admin page and enable it")
    sp.add_argument("--from-env", action="store_true", help="read it from HOMEBOUND_ADMIN_PASSWORD")
    sub.add_parser("status", help="show locations and paired phones")
    a = sub.add_parser("add-location", help="add a backup folder / drive")
    a.add_argument("path")
    a.add_argument("--label")
    r = sub.add_parser("remove-location", help="remove a backup location (keeps the files)")
    r.add_argument("id")
    s = sub.add_parser("assign", help="store a category on a specific location")
    s.add_argument("category")
    s.add_argument("location", help="location id or 'auto'")
    m = sub.add_parser("mirror", help="mirror all backups to a second location")
    m.add_argument("location", help="location id or 'none'")
    e = sub.add_parser("encryption", help="encrypt what is stored on the backup drives")
    e.add_argument("what", nargs="?", choices=("on", "off", "password"), help="password: set a new one, or unlock the backup")
    d = sub.add_parser("decrypt", help="get all files back from an encrypted backup drive (needs only its password)")
    d.add_argument("folder", help="the drive or backup folder")
    d.add_argument("destination", help="where to put the files")
    sub.add_parser("encoders", help="detect GPU video encoders")
    return p


COMMANDS = {"serve": cmd_serve, "pair": cmd_pair, "status": cmd_status, "add-location": cmd_add_location,
            "remove-location": cmd_remove_location, "assign": cmd_assign, "mirror": cmd_mirror,
            "encoders": cmd_encoders, "allow-restore": cmd_allow_restore, "set-password": cmd_set_password,
            "encryption": cmd_encryption, "decrypt": cmd_decrypt}


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    from .core import HomeboundCore
    from .storage import StorageError
    core = None
    try:
        core = None if args.cmd == "decrypt" else HomeboundCore()
        return COMMANDS[args.cmd](core, args)
    except StorageError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    finally:
        if core and args.cmd != "serve":  # its background work may still be using it
            core.db.close()
