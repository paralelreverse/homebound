"""GPU-accelerated downscaling of large videos (4K -> 1080p) with ffmpeg.

Encoder strategies, tried in order until one works:
  vaapi       decode + scale + encode on the GPU (AMD / Intel, Mesa or intel-media-driver)
  vaapi-sw    CPU decode, GPU scale + encode (for codecs the GPU can't decode)
  nvenc       NVIDIA: CUDA decode + scale_cuda + NVENC
  nvenc-sw    NVIDIA: CUDA/CPU decode, CPU scale, NVENC encode
  cpu         libx265 / libx264 (slow fallback)
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .crypt import is_sealed
from .storage import StorageError

CONTAINERS = {".mp4": "mp4", ".m4v": "mp4", ".mov": "mov", ".mkv": "matroska"}

QP_VAAPI = {"hevc": {"high": 22, "balanced": 25, "small": 28}, "h264": {"high": 20, "balanced": 23, "small": 26}}
CQ_NVENC = {"hevc": {"high": 23, "balanced": 26, "small": 29}, "h264": {"high": 21, "balanced": 24, "small": 27}}
CRF_X265 = {"high": 22, "balanced": 24, "small": 27}
CRF_X264 = {"high": 19, "balanced": 21, "small": 24}

# Below this ratio (output/original) replacing the phone copy is not worth it.
MIN_SAVING_RATIO = 0.85


def _env() -> dict:
    """ffmpeg reads encrypted videos from this program (see serve_decrypted), never through a proxy."""
    return {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "all_proxy")}


def _run(cmd: list[str], timeout: float = 30) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=_env())


@contextmanager
def serve_decrypted(vault, path: Path):
    """An address where ffmpeg can read an encrypted video, so that no readable copy is stored anywhere.  Only this
    computer can reach it, only with the random name, and only during the conversion."""
    name = "/" + secrets.token_urlsafe(24)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 300

        def log_message(self, *_):
            pass

        def do_GET(self):
            if self.path != name:
                self.send_error(404)
                return
            self.close_connection = True
            try:
                with vault.open(path) as f:
                    m = re.match(r"bytes=(\d+)-(\d*)$", self.headers.get("Range", ""))
                    start = int(m.group(1)) if m else 0
                    end = min(f.size, int(m.group(2)) + 1) if m and m.group(2) else f.size
                    if start >= f.size:
                        self.send_error(416)
                        return
                    self.send_response(206 if m else 200)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(end - start))
                    if m:
                        self.send_header("Content-Range", f"bytes {start}-{end - 1}/{f.size}")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    f.seek(start)
                    while start < end and (chunk := f.read(min(1 << 20, end - start))):
                        self.wfile.write(chunk)
                        start += len(chunk)
            except (OSError, StorageError):
                pass  # ffmpeg looked at another part, or stopped; a damaged file ends too early for it

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.block_on_close = False
    threading.Thread(target=server.serve_forever, name="homebound-video", daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}{name}"
    finally:
        server.shutdown()
        server.server_close()


def sha256_file(path: Path, opener=lambda path: open(path, "rb"), chunk: int = 4 << 20) -> str:
    h = hashlib.sha256()
    with opener(path) as f:
        while True:
            b = f.read(chunk)
            if not b:
                return h.hexdigest()
            h.update(b)


def probe(ffprobe: str, path: Path | str) -> dict | None:
    try:
        r = _run([ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)], 120)
        data = json.loads(r.stdout or "{}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    video = None
    has_audio = False
    for s in data.get("streams", []):
        if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic") and video is None:
            video = s
        elif s.get("codec_type") == "audio":
            has_audio = True
    if not video or not video.get("width") or not video.get("height"):
        return None
    try:
        duration = float(data.get("format", {}).get("duration") or video.get("duration") or 0)
    except ValueError:
        duration = 0.0
    pix = video.get("pix_fmt", "") or ""
    rotation = 0
    for sd in video.get("side_data_list", []) or []:
        if "rotation" in sd:
            try:
                rotation = int(round(float(sd["rotation"])))
            except (TypeError, ValueError):
                pass
    return {
        "rotation": rotation,
        "width": int(video["width"]),
        "height": int(video["height"]),
        "codec": video.get("codec_name", ""),
        "pix_fmt": pix,
        "ten_bit": "10" in pix or "p010" in pix or "12" in pix,
        "color_primaries": video.get("color_primaries"),
        "color_transfer": video.get("color_transfer"),
        "color_space": video.get("color_space"),
        "duration": duration,
        "has_audio": has_audio,
    }


def target_dims(width: int, height: int, short_side: int) -> tuple[int, int]:
    def even(x: float) -> int:
        return max(2, int(round(x / 2.0)) * 2)
    if width <= height:
        return even(short_side), even(height * short_side / width)
    return even(width * short_side / height), even(short_side)


class Transcoder(threading.Thread):
    def __init__(self, core):
        super().__init__(name="homebound-transcoder", daemon=True)
        self.core = core
        self.wake = threading.Event()
        self.stopping = False
        self.caps: dict | None = None
        self.current: dict | None = None
        self._proc: subprocess.Popen | None = None
        self._deferred: dict[str, float] = {}
        self._caps_lock = threading.Lock()

    # ------------------------------------------------------------ public
    def stop(self):
        self.stopping = True
        self.wake.set()
        p = self._proc
        if p and p.poll() is None:
            p.kill()

    def enqueue(self, device_id: str, sha: str, path: str, size: int):
        now = time.time()
        self.core.db.execute(
            "INSERT OR IGNORE INTO transcodes(device_id, orig_sha256, path, state, orig_size, created, updated) "
            "VALUES (?,?,?,?,?,?,?)", (device_id, sha, path, "queued", size, now, now))
        self._deferred.pop(sha, None)
        self.wake.set()

    def retry_failed(self):
        self.core.db.execute("UPDATE transcodes SET state='queued', error=NULL, updated=? WHERE state='failed'",
                             (time.time(),))
        self._deferred.clear()
        self.wake.set()

    def status(self) -> dict:
        rows = self.core.db.query("SELECT state, COUNT(*) AS n FROM transcodes GROUP BY state")
        jobs = self.core.db.query(
            "SELECT t.*, d.name AS device FROM transcodes t LEFT JOIN devices d ON d.id = t.device_id "
            "WHERE t.state IN ('queued','running','done','failed') ORDER BY t.updated DESC LIMIT 100")
        saved = self.core.db.one(
            "SELECT COALESCE(SUM(orig_size - out_size), 0) AS s FROM transcodes WHERE state='delivered'")["s"]
        return {"caps": self.caps, "current": self.current, "counts": {r["state"]: r["n"] for r in rows},
                "jobs": [dict(j) for j in jobs], "saved_bytes": saved}

    # ------------------------------------------------------- detection
    def ffmpeg_paths(self) -> tuple[str | None, str | None]:
        cfg = self.core.config.transcode()
        ff = shutil.which(cfg.get("ffmpeg") or "ffmpeg")
        fp = shutil.which(cfg.get("ffprobe") or "ffprobe")
        return ff, fp

    def detect(self, force: bool = False) -> dict:
        with self._caps_lock:
            if self.caps is not None and not force:
                return self.caps
            caps = {"ffmpeg": None, "ffprobe": None, "version": "", "vaapi": {}, "nvenc": {},
                    "cpu": {}, "scale_cuda": False, "vaapi_device": None, "error": ""}
            ff, fp = self.ffmpeg_paths()
            caps["ffmpeg"], caps["ffprobe"] = ff, fp
            if not ff or not fp:
                caps["error"] = "ffmpeg/ffprobe not found"
                self.caps = caps
                return caps
            try:
                caps["version"] = (_run([ff, "-hide_banner", "-version"]).stdout.splitlines() or [""])[0]
                encoders = _run([ff, "-hide_banner", "-encoders"]).stdout
                filters = _run([ff, "-hide_banner", "-filters"]).stdout
            except (OSError, subprocess.SubprocessError) as e:
                caps["error"] = str(e)
                self.caps = caps
                return caps
            caps["scale_cuda"] = " scale_cuda " in filters
            caps["cpu"] = {"libx265": " libx265 " in encoders, "libx264": " libx264 " in encoders}
            test_src = ["-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=0.2"]

            # VAAPI (AMD / Intel)
            cfg_dev = self.core.config.transcode().get("vaapi_device", "auto")
            devices = sorted(glob.glob("/dev/dri/renderD*")) if cfg_dev == "auto" else [cfg_dev]
            for dev in devices:
                ok = {}
                for codec in ("hevc", "h264"):
                    if f" {codec}_vaapi " not in encoders:
                        continue
                    try:
                        r = _run([ff, "-hide_banner", "-v", "error", "-init_hw_device", f"vaapi=va:{dev}",
                                  "-filter_hw_device", "va", *test_src, "-vf", "format=nv12,hwupload",
                                  "-c:v", f"{codec}_vaapi", "-f", "null", "-"])
                        ok[codec] = r.returncode == 0
                    except (OSError, subprocess.SubprocessError):
                        ok[codec] = False
                if any(ok.values()):
                    caps["vaapi"], caps["vaapi_device"] = ok, dev
                    break
            # NVENC (NVIDIA)
            for codec in ("hevc", "h264"):
                if f" {codec}_nvenc " not in encoders:
                    continue
                try:
                    r = _run([ff, "-hide_banner", "-v", "error", *test_src, "-c:v", f"{codec}_nvenc", "-f", "null", "-"])
                    caps["nvenc"][codec] = r.returncode == 0
                except (OSError, subprocess.SubprocessError):
                    caps["nvenc"][codec] = False
            self.caps = caps
            return caps

    def available_summary(self) -> str:
        c = self.caps or {}
        parts = []
        if any(c.get("vaapi", {}).values()):
            parts.append(f"VA-API ({c.get('vaapi_device')})")
        if any(c.get("nvenc", {}).values()):
            parts.append("NVIDIA NVENC")
        if any(c.get("cpu", {}).values()):
            parts.append("CPU")
        if c.get("error"):
            return c["error"]
        return ", ".join(parts) if parts else "no usable encoder"

    # --------------------------------------------------------- main loop
    def run(self):
        self.core.db.execute("UPDATE transcodes SET state='queued', progress=0 WHERE state='running'")
        try:
            self.detect()
        except Exception as e:  # noqa: BLE001
            self.caps = {"error": str(e)}
        while not self.stopping:
            job = self._next_job()
            if not job:
                self.wake.wait(30)
                self.wake.clear()
                continue
            try:
                self._process(dict(job))
            except Exception as e:  # noqa: BLE001
                self._set(job, state="failed", error=f"internal error: {e}")
            finally:
                self.current = None
                self.core.sealer.wake.set()  # it leaves a file alone that is being read here

    def _next_job(self):
        if not self.core.config.transcode().get("enabled", True):
            return None
        now = time.time()
        rows = self.core.db.query(
            "SELECT t.* FROM transcodes t JOIN devices d ON d.id = t.device_id "
            "WHERE t.state='queued' AND d.wants_transcodes=1 ORDER BY t.created LIMIT 50")
        for r in rows:
            if now - self._deferred.get(r["orig_sha256"], 0) > 600:
                return r
        return None

    def _set(self, job, **fields):
        fields["updated"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.core.db.execute(f"UPDATE transcodes SET {cols} WHERE device_id=? AND orig_sha256=?",
                             (*fields.values(), job["device_id"], job["orig_sha256"]))

    def _process(self, job: dict):
        self.current = {"device_id": job["device_id"], "path": job["path"], "progress": 0.0, "encoder": "", "from": "",
                        "to": "", "src": ""}
        work = self.core.paths.data_dir / "converting"
        shutil.rmtree(work, ignore_errors=True)
        try:
            self._convert(job, work)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _convert(self, job: dict, work: Path):
        core = self.core
        cfg = core.config.transcode()
        caps = self.detect()
        dev = job["device_id"]
        frow = core.db.one("SELECT * FROM files WHERE device_id=? AND sha256=? ORDER BY problem IS NOT NULL LIMIT 1",
                           (dev, job["orig_sha256"]))
        if not frow:
            self._set(job, state="failed", error="original file is no longer in the backup")
            return
        try:
            src = core.storage.abs_path(frow["location_id"], frow["rel_path"])
        except StorageError:
            self._deferred[job["orig_sha256"]] = time.time()  # drive offline: try again later
            return
        self.current["src"] = str(src)
        if frow["problem"] or core.checker.state(frow, full=False) != "":
            self._deferred[job["orig_sha256"]] = time.time()  # missing or damaged: wait until the phone sent it again
            return
        if caps.get("error") or not caps.get("ffmpeg"):
            self._set(job, state="failed", error=caps.get("error") or "ffmpeg not available")
            return
        suffix = Path(job["path"]).suffix.lower()
        container = CONTAINERS.get(suffix)
        if not container:
            self._set(job, state="skipped", error=f"{suffix} videos are not downscaled")
            return
        if is_sealed(src):
            if not core.vault.ready:
                self._deferred[job["orig_sha256"]] = time.time()  # until the password is entered
                return
            with serve_decrypted(core.vault, src) as address:
                self._downscale(job, frow, address, src, suffix, container, cfg, caps, work)
        else:
            self._downscale(job, frow, str(src), src, suffix, container, cfg, caps, work)

    def _downscale(self, job: dict, frow, source: str, src: Path, suffix: str, container: str, cfg: dict, caps: dict,
                   work: Path):
        """source: where ffmpeg reads the original, `src` on the drive."""
        core, dev = self.core, job["device_id"]
        info = probe(caps["ffprobe"], source)
        if not info:
            if not src.exists():  # it was encrypted this moment, and has another name now
                self._set(job, state="queued", progress=0)
                return
            self._set(job, state="skipped", error="not a readable video")
            return
        target = int(cfg.get("target_height", 1080))
        if min(info["width"], info["height"]) <= target:
            self._set(job, state="skipped", error=f"already {info['width']}x{info['height']}")
            return

        devfolder = core.device_folder(dev)
        plain_rel = out_rel = f"{devfolder}/.transcoded/{job['orig_sha256']}{suffix}"
        sealed = core.vault.seal_new()
        if sealed:  # ffmpeg has to go back in the file it writes: it does that on this PC's own disk
            out = work / f"small{suffix}"
            out.parent.mkdir(parents=True, exist_ok=True)
            if shutil.disk_usage(work).free < 2 * frow["size"] + (1 << 30):
                self._set(job, state="failed", error="not enough free space on this PC's own disk to convert this video")
                return
        else:
            out = core.storage.abs_path(frow["location_id"], out_rel)
            out.parent.mkdir(parents=True, exist_ok=True)
        tw, th = target_dims(info["width"], info["height"], target)
        self.current.update({"from": f"{info['width']}x{info['height']}", "to": f"{tw}x{th}"})
        self._set(job, state="running", progress=0, error=None)
        core.events.log(f"Downscaling {Path(job['path']).name} ({info['width']}x{info['height']} -> {tw}x{th})",
                        device_id=dev)

        errors = []
        used = None
        encoded = out.with_name(out.name + ".encoding")
        for strategy in self._strategies(cfg, caps):
            for reencode_audio in (False, True):
                if self.stopping:
                    encoded.unlink(missing_ok=True)
                    self._set(job, state="queued", progress=0)
                    return
                cmd = self._command(strategy, caps, cfg, source, encoded, info, tw, th, container, reencode_audio)
                self.current["encoder"] = strategy
                ok, err = self._execute(cmd, info["duration"], job)
                if ok and self._verify(caps, encoded, info):
                    used = strategy
                    break
                errors.append(f"{strategy}: {err.strip()[-300:] if err else 'invalid output'}")
                encoded.unlink(missing_ok=True)
                if not ("codec not currently supported" in err or "Could not find tag" in err):
                    break  # audio was not the problem
            if used:
                break
        if not used:
            self._set(job, state="failed", error="\n".join(errors)[-2000:])
            core.events.log(f"Downscaling failed for {Path(job['path']).name}", "error", dev)
            return
        if not self._finalize(caps, encoded, out, info, container):
            encoded.unlink(missing_ok=True)
            self._set(job, state="failed", error="could not write rotation metadata")
            return

        out_size = out.stat().st_size
        orig_size = frow["size"]
        if out_size >= orig_size * MIN_SAVING_RATIO:
            out.unlink(missing_ok=True)
            self._set(job, state="skipped", error="the 1080p version would not be meaningfully smaller")
            return
        out_sha = sha256_file(out)
        if not core.checker.original_is_safe(dev, job["orig_sha256"]):  # never offer to replace the only good copy
            out.unlink(missing_ok=True)
            self._deferred[job["orig_sha256"]] = time.time()
            self._set(job, state="queued", progress=0)
            return
        if sealed:
            root = core.storage.root(frow["location_id"])
            core.vault.put_on(frow["location_id"], root)
            out_rel = core.free_name(root, plain_rel, True)
            dst = root / out_rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".homebound-tmp")
            try:
                core.vault.copy(out, tmp, out_size, core.details(plain_rel, time.time(), out_size, out_sha, time.time(), False))
                os.replace(tmp, dst)
            finally:
                tmp.unlink(missing_ok=True)
        self._set(job, state="done", progress=1.0, out_rel=out_rel, out_sha256=out_sha, out_size=out_size,
                  location_id=frow["location_id"], encoder=used, error=None)
        core.events.log(f"Ready for phone: {Path(job['path']).name} {orig_size / 1e6:.0f} MB -> "
                        f"{out_size / 1e6:.0f} MB ({used})", device_id=dev)

    def _strategies(self, cfg: dict, caps: dict) -> list[str]:
        codec = cfg.get("codec", "hevc")
        choice = cfg.get("encoder", "auto")
        vaapi = caps.get("vaapi", {}).get(codec)
        nvenc = caps.get("nvenc", {}).get(codec)
        cpu = caps.get("cpu", {}).get("libx264") or caps.get("cpu", {}).get("libx265")
        order = []
        if choice in ("auto", "nvenc") and nvenc:
            order += (["nvenc"] if caps.get("scale_cuda") else []) + ["nvenc-sw"]
        if choice in ("auto", "vaapi") and vaapi:
            order += ["vaapi", "vaapi-sw"]
        if (choice in ("auto", "cpu") or not order) and cpu:
            order.append("cpu")
        return order

    def _command(self, strategy, caps, cfg, src, out, info, tw, th, container, reencode_audio) -> list[str]:
        codec = cfg.get("codec", "hevc")
        quality = cfg.get("quality", "balanced")
        ten = info["ten_bit"] and codec == "hevc"
        dev = caps.get("vaapi_device")
        cmd = [caps["ffmpeg"], "-hide_banner", "-nostdin", "-y", "-v", "error"]
        if strategy == "vaapi":
            cmd += ["-noautorotate", "-hwaccel", "vaapi", "-hwaccel_device", dev,
                    "-hwaccel_output_format", "vaapi", "-i", str(src),
                    "-vf", f"scale_vaapi=w={tw}:h={th}:format={'p010' if ten else 'nv12'}",
                    "-c:v", f"{codec}_vaapi", "-rc_mode", "CQP", "-qp", str(QP_VAAPI[codec][quality])]
        elif strategy == "vaapi-sw":
            cmd += ["-init_hw_device", f"vaapi=va:{dev}", "-filter_hw_device", "va",
                    "-noautorotate", "-i", str(src),
                    "-vf", f"scale={tw}:{th}:flags=bicubic,format={'p010le' if ten else 'nv12'},hwupload",
                    "-c:v", f"{codec}_vaapi", "-rc_mode", "CQP", "-qp", str(QP_VAAPI[codec][quality])]
        elif strategy == "nvenc":
            cmd += ["-noautorotate", "-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-i", str(src),
                    "-vf", f"scale_cuda={tw}:{th}" + ("" if ten else ":format=nv12"),
                    "-c:v", f"{codec}_nvenc", "-preset", "p5", "-tune", "hq", "-rc", "vbr",
                    "-cq", str(CQ_NVENC[codec][quality]), "-b:v", "0"]
        elif strategy == "nvenc-sw":
            cmd += ["-noautorotate", "-hwaccel", "cuda", "-i", str(src),
                    "-vf", f"scale={tw}:{th}:flags=bicubic,format={'p010le' if ten else 'yuv420p'}",
                    "-c:v", f"{codec}_nvenc", "-preset", "p5", "-tune", "hq", "-rc", "vbr",
                    "-cq", str(CQ_NVENC[codec][quality]), "-b:v", "0"]
        else:  # cpu
            cmd += ["-noautorotate", "-i", str(src), "-vf", f"scale={tw}:{th}:flags=bicubic"]
            if codec == "hevc" and caps.get("cpu", {}).get("libx265"):
                cmd += ["-c:v", "libx265", "-preset", "medium", "-crf", str(CRF_X265[quality]),
                        "-pix_fmt", "yuv420p10le" if ten else "yuv420p"]
            else:
                codec = "h264"
                cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", str(CRF_X264[quality]), "-pix_fmt", "yuv420p"]
        if ten and strategy != "cpu":
            cmd += ["-profile:v", "main10"]
        if codec == "hevc" and container in ("mp4", "mov"):
            cmd += ["-tag:v", "hvc1"]
        for key, opt in (("color_primaries", "-color_primaries"), ("color_transfer", "-color_trc"),
                         ("color_space", "-colorspace")):
            val = info.get(key)
            if val and val not in ("unknown", "reserved", "unspecified"):
                cmd += [opt, val]
        cmd += ["-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0"]
        cmd += ["-c:a", "aac", "-b:a", "192k"] if reencode_audio else ["-c:a", "copy"]
        if container in ("mp4", "mov"):
            cmd += ["-movflags", "+faststart"]
        cmd += ["-f", container, "-progress", "pipe:1", "-nostats", str(out)]
        return cmd

    def _finalize(self, caps, encoded: Path, out: Path, info: dict, container: str) -> bool:
        """The GPU pipeline runs with -noautorotate (rotating hardware frames is
        not possible) and ffmpeg drops the phone's rotation flag when encoding.
        Put it back with a quick stream copy so portrait videos stay portrait."""
        if not info.get("rotation"):
            os.replace(encoded, out)
            return True
        cmd = [caps["ffmpeg"], "-hide_banner", "-nostdin", "-y", "-v", "error",
               "-display_rotation:v:0", str(info["rotation"]), "-i", str(encoded),
               "-map", "0", "-map_metadata", "0", "-c", "copy"]
        if container in ("mp4", "mov"):
            cmd += ["-movflags", "+faststart"]
        cmd += ["-f", container, str(out)]
        try:
            r = _run(cmd, timeout=1800)
        except (OSError, subprocess.SubprocessError):
            return False
        encoded.unlink(missing_ok=True)
        return r.returncode == 0 and out.exists()

    def _execute(self, cmd: list[str], duration: float, job) -> tuple[bool, str]:
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                    encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, env=_env())
        except OSError as e:
            return False, str(e)
        self._proc = proc
        err_chunks: list[str] = []
        t = threading.Thread(target=lambda: err_chunks.append(proc.stderr.read()), daemon=True)
        t.start()
        last_write = 0.0
        for line in proc.stdout:
            if self.stopping:
                proc.kill()
                break
            key, _, val = line.strip().partition("=")
            if key in ("out_time_us", "out_time_ms") and duration > 0:
                try:
                    progress = min(0.999, int(val) / 1e6 / duration)
                except ValueError:
                    continue
                if self.current is not None:
                    self.current["progress"] = progress
                if time.time() - last_write > 2:
                    last_write = time.time()
                    self._set(job, progress=progress)
        proc.wait()
        t.join(5)
        proc.stdout.close()
        proc.stderr.close()
        self._proc = None
        return proc.returncode == 0 and not self.stopping, "".join(err_chunks)

    def _verify(self, caps, out: Path, src_info: dict) -> bool:
        if not out.exists() or out.stat().st_size == 0:
            return False
        info = probe(caps["ffprobe"], out)
        if not info:
            return False
        if src_info["duration"] > 0 and abs(info["duration"] - src_info["duration"]) > max(1.5, 0.02 * src_info["duration"]):
            return False
        return True
