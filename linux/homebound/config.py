"""Paths and the JSON configuration file."""

from __future__ import annotations

import copy
import json
import os
import secrets
import socket
import threading
from pathlib import Path

from . import CATEGORIES, DEFAULT_PORT, DISCOVERY_PORT


def _xdg(var: str, fallback: str) -> Path:
    value = os.environ.get(var)
    return Path(value) if value else Path.home() / fallback


class Paths:
    """Where config and state live.  Inside Flatpak the XDG variables already
    point at ~/.var/app/<app-id>/..., so the same code works everywhere."""

    def __init__(self, home: Path | None = None):
        home = home or (Path(os.environ["HOMEBOUND_HOME"]) if os.environ.get("HOMEBOUND_HOME") else None)
        if home:
            self.config_dir = home / "config"
            self.data_dir = home / "data"
        else:
            self.config_dir = _xdg("XDG_CONFIG_HOME", ".config") / "homebound"
            self.data_dir = _xdg("XDG_DATA_HOME", ".local/share") / "homebound"
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_file = self.config_dir / "config.json"
        self.db_file = self.data_dir / "homebound.sqlite3"
        self.tls_dir = self.data_dir / "tls"


QUALITY_LEVELS = ("high", "balanced", "small")
ENCODERS = ("auto", "vaapi", "nvenc", "cpu")
CODECS = ("hevc", "h264")

DEFAULTS: dict = {
    "server_id": None,
    "server_name": None,
    "port": DEFAULT_PORT,
    "discovery_port": DISCOVERY_PORT,
    # [{"id": "...", "label": "HDD 1", "path": "/mnt/hdd1/PhoneBackup"}]
    "locations": [],
    # category -> location id; categories not listed use "auto"
    "category_locations": {},
    # optional second copy of everything on another drive
    "mirror_location": None,
    # never fill a drive beyond this much free space
    "min_free_gb": 5,
    # keep older versions of files that changed on the phone
    "keep_versions": True,
    # encrypt what is stored on the backup drives (the key is in the data folder, see crypt.py)
    "encrypt": False,
    # read every backed-up file once in this many days and compare its checksum (0 = never)
    "check_every_days": 30,
    # warn when a phone has no complete backup, or the mirror drive isn't connected, for this many days (0 = never)
    "warn_after_days": 7,
    # ask GitHub once a day whether a newer version is out (nothing about you is sent)
    "check_updates": True,
    "run_in_background": True,
    # the user accepted the alpha notice (desktop app or admin page)
    "alpha_accepted": False,
    "transcode": {
        "enabled": True,
        "encoder": "auto",          # auto | vaapi | nvenc | cpu
        "codec": "hevc",            # hevc | h264
        "target_height": 1080,      # short side of the phone copy
        "quality": "balanced",      # high | balanced | small
        "vaapi_device": "auto",     # auto or /dev/dri/renderD128 ...
        "ffmpeg": "ffmpeg",
        "ffprobe": "ffprobe",
        # keep the phone-sized copy after the phone took it, so a new phone can be restored with it
        "keep_small_copies": True,
    },
    # phone link (desktop app only): pop-ups for the phone's notifications, except from these apps
    "link": {
        "notifications": True,
        "muted_apps": [],
    },
    # browser admin page for servers without a desktop (TrueNAS, home servers)
    "web_admin": {
        "enabled": False,
        "port": 47802,
        "password_hash": None,
    },
}


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class ConfigStore:
    """Thread-safe JSON config.  Reloads itself when another process (the CLI)
    edits the file."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self._mtime = 0.0
        self._data: dict = {}
        self.listeners: list = []
        self.load()

    def load(self) -> None:
        with self._lock:
            raw = {}
            if self.path.exists():
                try:
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    raw = {}
                self._mtime = self.path.stat().st_mtime
            data = _merge(DEFAULTS, raw)
            changed = False
            if not data.get("server_id"):
                data["server_id"] = secrets.token_hex(8)
                changed = True
            if not data.get("server_name"):
                data["server_name"] = socket.gethostname() or "Linux PC"
                changed = True
            self._data = data
            if changed or not self.path.exists():
                self._write()

    def maybe_reload(self) -> bool:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            return False
        if mtime != self._mtime:
            self.load()
            for cb in list(self.listeners):
                try:
                    cb()
                except Exception:  # noqa: BLE001 - listeners must not break reload
                    pass
            return True
        return False

    def _write(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)
        self._mtime = self.path.stat().st_mtime

    def snapshot(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._data)

    def get(self, key: str, default=None):
        with self._lock:
            return copy.deepcopy(self._data.get(key, default))

    def transcode(self) -> dict:
        return self.get("transcode")

    def update(self, fn) -> dict:
        """fn(data) mutates a copy of the config; the result is saved."""
        with self._lock:
            data = copy.deepcopy(self._data)
            fn(data)
            self._data = data
            self._write()
            snap = copy.deepcopy(self._data)
        for cb in list(self.listeners):
            try:
                cb()
            except Exception:  # noqa: BLE001
                pass
        return snap

    def location_for_category(self, category: str) -> str:
        if category not in CATEGORIES:
            return "auto"
        return self.get("category_locations", {}).get(category, "auto")
