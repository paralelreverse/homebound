"""Browser admin page for servers without a desktop (TrueNAS, a home server in a cupboard).

Served over HTTPS (the same self-signed certificate the phones pin) on its own port, protected by
a password (HTTP Basic auth, user name "admin").  It can do everything the desktop window can:
pair phones (QR code), manage drives, allow restores, video settings and the activity log.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import ALPHA_SHORT, ALPHA_TEXT, ALPHA_TITLE, APP_NAME, CATEGORIES, VERSION
from .certgen import server_ssl_context
from .config import CODECS, ENCODERS, QUALITY_LEVELS
from .core import ApiError, local_ipv4_addresses
from .storage import StorageError

log = logging.getLogger("homebound.web")
PBKDF2_ROUNDS = 240_000


# ---------------------------------------------------------------- passwords
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt.hex()}${dk.hex()}"


def check_password(password: str, stored: str | None) -> bool:
    try:
        algo, rounds, salt, digest = (stored or "").split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds))
        return hmac.compare_digest(dk.hex(), digest)
    except (ValueError, TypeError):
        return False


def set_password(core, password: str) -> None:
    if len(password) < 8:
        raise ValueError("the admin password must be at least 8 characters long")
    h = hash_password(password)
    core.config.update(lambda d: d["web_admin"].update(password_hash=h, enabled=True))


def qr_svg(text: str) -> str:
    try:
        import segno
    except ImportError:
        return ""
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="svg", scale=6, border=3, dark="#000", light="#fff",
                                     xmldecl=False, svgns=True)
    return buf.getvalue().decode()


# ------------------------------------------------------------------ handler
class AdminHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"{APP_NAME}-admin"
    sys_version = ""
    timeout = 60

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.client_address[0], fmt % args)

    @property
    def core(self):
        return self.server.core

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    # ------------------------------------------------------------ plumbing
    def _authorized(self) -> bool:
        hdr = self.headers.get("Authorization", "")
        if not hdr.startswith("Basic "):
            return False
        try:
            user, _, pw = base64.b64decode(hdr[6:]).decode("utf-8").partition(":")
        except (ValueError, UnicodeDecodeError):
            return False
        ok = check_password(pw, self.core.config.get("web_admin", {}).get("password_hash"))
        return ok and hmac.compare_digest(user.encode(), b"admin")

    def _dispatch(self, method: str):
        path = self.path.split("?", 1)[0]
        self._read_body = False
        try:
            if not self._authorized():
                time.sleep(1)  # slow down password guessing
                self._drain()
                body = b"Password required"
                self.send_response(401)
                self.send_header("WWW-Authenticate", f'Basic realm="{APP_NAME}", charset="UTF-8"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if method == "POST" and self.headers.get("X-Homebound") != "1":
                # Plain HTML forms from other sites can't set this header (cross-site request forgery).
                raise ApiError(403, "forbidden", "missing X-Homebound header")
            if method == "GET" and path in ("/", "/index.html"):
                return self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            name = f"{method.lower()}_{path.strip('/').replace('api/', '', 1)}"
            m = re.fullmatch(r"(post)_(devices|locations)/([0-9a-f]+)/([a-z-]+)", name)
            if m:
                return getattr(self, f"post_{m.group(2)}_{m.group(4).replace('-', '_')}")(m.group(3))
            handler = getattr(self, re.sub(r"[^a-z_]", "_", name), None)
            if not handler:
                raise ApiError(404, "not_found")
            handler()
        except ApiError as e:
            self._drain()
            self._json({"error": e.code, "message": e.message}, e.status)
        except (StorageError, ValueError) as e:
            self._drain()
            self._json({"error": "bad_request", "message": str(e)}, 400)
        except (ConnectionError, ssl.SSLError):
            self.close_connection = True
        except Exception as e:  # noqa: BLE001
            log.exception("admin request failed")
            self._drain()
            self._json({"error": "internal", "message": str(e)}, 500)

    def _drain(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not self._read_body and n:
            if n <= 1 << 20:
                # read it, so closing doesn't reset the connection before the client sees the answer
                self.rfile.read(n)
                self._read_body = True
            else:
                self.close_connection = True

    def _send(self, status: int, data: bytes, ctype: str):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data:; style-src 'unsafe-inline'; "
                         "script-src 'unsafe-inline'")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, status: int = 200):
        self._send(status, json.dumps(obj).encode(), "application/json")

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1 << 20:
            raise ApiError(413, "too_large")
        raw = self.rfile.read(n) if n else b""
        self._read_body = True
        try:
            obj = json.loads(raw or b"{}")
        except ValueError:
            raise ApiError(400, "bad_json") from None
        if not isinstance(obj, dict):
            raise ApiError(400, "bad_json")
        return obj

    # ---------------------------------------------------------------- reads
    def get_state(self):
        core = self.core
        cfg = core.config.snapshot()
        devices = core.list_devices()
        for d in devices:
            d.pop("last_backup_stats", None)
        self._json({
            "app": {"name": APP_NAME, "version": VERSION},
            "alpha": {"accepted": cfg["alpha_accepted"], "title": ALPHA_TITLE, "text": ALPHA_TEXT, "short": ALPHA_SHORT},
            "server": {"name": cfg["server_name"], "port": cfg["port"], "discovery_port": cfg["discovery_port"],
                       "addresses": local_ipv4_addresses(), "fingerprint": core.fingerprint, **core.server_state},
            "devices": devices,
            "locations": core.storage.all_status(),
            "categories": {k: v[0] for k, v in CATEGORIES.items()},
            "category_locations": cfg["category_locations"],
            "mirror_location": cfg["mirror_location"],
            "mirror": core.mirror.status,
            "check": {**core.checker.status(), "summary": core.checker.summary()},
            "encryption": core.vault.status(),
            "alerts": core.alerts.current(),
            "updates": core.updates.status(),
            "warn_after_days": cfg["warn_after_days"],
            "min_free_gb": cfg["min_free_gb"],
            "keep_versions": cfg["keep_versions"],
            "transcode": cfg["transcode"],
            "transcoder": core.transcoder.status(),
            "choices": {"encoder": ENCODERS, "codec": CODECS, "quality": QUALITY_LEVELS},
            "events": core.events.recent(150),
        })

    def get_browse(self):
        """Sub-folders of a folder, to pick a backup location inside the container."""
        from urllib.parse import parse_qsl
        q = dict(parse_qsl(self.path.partition("?")[2]))
        p = Path(q.get("path") or "/").resolve()
        try:
            dirs = sorted(c.name for c in p.iterdir() if c.is_dir() and not c.name.startswith("."))[:500]
        except OSError as e:
            raise ApiError(400, "unreadable", str(e)) from None
        self._json({"path": str(p), "parent": str(p.parent) if p != p.parent else None, "dirs": dirs,
                    "writable": os.access(p, os.W_OK)})

    # --------------------------------------------------------------- writes
    def post_pair(self):
        b = self._body()
        p = self.core.create_pairing(restore=bool(b.get("restore")))
        self._json({"uri": p["uri"], "expires": p["expires"], "addresses": p["addresses"], "svg": qr_svg(p["uri"])})

    def post_accept_alpha(self):
        self._body()
        self.core.config.update(lambda d: d.update(alpha_accepted=True))
        self._json({"ok": True})

    def post_devices_remove(self, device_id):
        self._body()
        self.core.remove_device(device_id)
        self._json({"ok": True})

    def post_devices_restore_access(self, device_id):
        self.core.set_restore_access(device_id, bool(self._body().get("allowed")))
        self._json({"ok": True})

    def post_locations(self):
        b = self._body()
        loc = self.core.storage.add_location(str(b.get("path", "")), (b.get("label") or "").strip() or None)
        self._json(loc)

    def post_locations_remove(self, loc_id):
        self._body()
        self.core.storage.remove_location(loc_id)
        self._json({"ok": True})

    def post_assign(self):
        b = self._body()
        cat, loc = b.get("category"), b.get("location") or "auto"
        if cat not in CATEGORIES or (loc != "auto" and not self.core.storage.location(loc)):
            raise ApiError(400, "bad_request", "unknown category or location")

        def fn(d):
            if loc == "auto":
                d["category_locations"].pop(cat, None)
            else:
                d["category_locations"][cat] = loc
        self.core.config.update(fn)
        self._json({"ok": True})

    def post_mirror(self):
        loc = self._body().get("location") or None
        if loc and not self.core.storage.location(loc):
            raise ApiError(400, "bad_request", "unknown location")
        self.core.config.update(lambda d: d.__setitem__("mirror_location", loc))
        self.core.mirror.wake.set()
        self._json({"ok": True})

    def post_encryption(self):
        b, vault = self._body(), self.core.vault
        password, action = str(b.get("password") or ""), b.get("action")
        if action == "on":
            self._json({"how": vault.turn_on(password)})
            return
        if action not in ("off", "password", "unlock"):
            raise ApiError(400, "bad_request")
        vault.turn_off() if action == "off" else (vault.unlock if action == "unlock" else vault.change_password)(password)
        self._json({"ok": True})

    def post_check(self):
        self._body()
        self.core.checker.check_now()
        self._json({"ok": True})

    def post_settings(self):
        b = self._body()
        tc_in = b.get("transcode") or {}

        def fn(d):
            if "server_name" in b and str(b["server_name"]).strip():
                d["server_name"] = str(b["server_name"]).strip()[:60]
            if "min_free_gb" in b:
                d["min_free_gb"] = max(0.0, float(b["min_free_gb"]))
            if "warn_after_days" in b:
                d["warn_after_days"] = max(0, min(365, int(b["warn_after_days"])))
            if "check_updates" in b:
                d["check_updates"] = bool(b["check_updates"])
            if "keep_versions" in b:
                d["keep_versions"] = bool(b["keep_versions"])
            tc = d["transcode"]
            for key, allowed in (("encoder", ENCODERS), ("codec", CODECS), ("quality", QUALITY_LEVELS)):
                if key in tc_in and tc_in[key] in allowed:
                    tc[key] = tc_in[key]
            for key in ("enabled", "keep_small_copies"):
                if key in tc_in:
                    tc[key] = bool(tc_in[key])
            if "target_height" in tc_in and int(tc_in["target_height"]) in (720, 1080, 1440):
                tc["target_height"] = int(tc_in["target_height"])
        self.core.config.update(fn)
        self.core.transcoder.wake.set()
        self._json({"ok": True})

    def post_transcodes_retry(self):
        self._body()
        self.core.transcoder.retry_failed()
        self._json({"ok": True})

    def post_encoders_detect(self):
        self._body()
        self._json(self.core.transcoder.detect(force=True))


class AdminServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, core, ctx: ssl.SSLContext):
        self.core = core
        self.ssl_ctx = ctx
        super().__init__(addr, AdminHandler)

    def finish_request(self, request, client_address):
        request.settimeout(20)
        try:
            tls = self.ssl_ctx.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError):
            return
        try:
            self.RequestHandlerClass(tls, client_address, self)
        except (ssl.SSLError, OSError, ConnectionError):
            pass
        finally:
            try:
                tls.close()
            except OSError:
                pass


def start_admin_server(core, port: int) -> AdminServer:
    srv = AdminServer(("0.0.0.0", port), core, server_ssl_context(core.cert_path, core.key_path))
    threading.Thread(target=srv.serve_forever, name="homebound-admin", daemon=True).start()
    return srv


# --------------------------------------------------------------------- page
PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Proto-link</title>
<style>
:root{--bg:#f6f5f4;--card:#fff;--fg:#1e1e1e;--dim:#6b6b6b;--line:#e3e1de;--acc:#3a6ea5;--ok:#2e7d32;--bad:#c62828;--warn:#a36200}
@media (prefers-color-scheme:dark){:root{--bg:#1d1d1f;--card:#2a2a2d;--fg:#eee;--dim:#a0a0a6;--line:#3a3a3e;--acc:#78aee6;--ok:#7bc47f;--bad:#ef7a7a;--warn:#e6b35c}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,-apple-system,"Segoe UI",Cantarell,sans-serif}
header{display:flex;align-items:center;gap:16px;padding:14px 20px;border-bottom:1px solid var(--line);background:var(--card);position:sticky;top:0;z-index:2}
header h1{font-size:18px;margin:0}header .sub{color:var(--dim);font-size:13px}
nav{display:flex;gap:4px;margin-left:auto;flex-wrap:wrap}nav button{background:none;border:0;color:var(--dim);padding:8px 12px;border-radius:8px;font:inherit;cursor:pointer}
nav button.on{background:var(--bg);color:var(--fg);font-weight:600}
main{max-width:860px;margin:0 auto;padding:20px 16px 60px}
section{display:none}section.on{display:block}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px;margin-bottom:16px}
.card h2{font-size:15px;margin:0 0 4px}.card p.d{color:var(--dim);margin:0 0 12px;font-size:13px}
.row{display:flex;align-items:center;gap:12px;padding:10px 0;border-top:1px solid var(--line)}.row:first-of-type{border-top:0}
.row .t{flex:1;min-width:0}.row .t b{display:block}.row .t span{color:var(--dim);font-size:13px;white-space:pre-line;overflow-wrap:anywhere}
a.b{display:inline-block;text-decoration:none;white-space:nowrap}a.b,button.b{background:var(--acc);color:#fff;border:0;border-radius:8px;padding:8px 14px;font:inherit;cursor:pointer}
button.g{background:none;color:var(--fg);border:1px solid var(--line);border-radius:8px;padding:6px 12px;font:inherit;cursor:pointer}
button.x{background:none;border:1px solid var(--line);color:var(--bad);border-radius:8px;padding:6px 10px;cursor:pointer}
input[type=text],input[type=password],input[type=number],select{background:var(--bg);color:var(--fg);border:1px solid var(--line);border-radius:8px;padding:7px 9px;font:inherit}
input[type=text],input[type=password]{width:100%}#encForm input{margin-bottom:8px}label.sw{display:flex;align-items:center;gap:8px;cursor:pointer;font-size:13px;color:var(--dim)}
.ok{color:var(--ok)}.bad{color:var(--bad)}.warn{color:var(--warn)}
.bar{height:6px;background:var(--line);border-radius:3px;overflow:hidden;margin-top:6px}.bar i{display:block;height:100%;background:var(--acc)}
#qr{display:flex;flex-direction:column;align-items:center;gap:10px;text-align:center}#qr svg{width:260px;height:260px;background:#fff;border-radius:8px}
code{font-size:12px;overflow-wrap:anywhere;color:var(--dim)}
.ev{font-size:13px;padding:6px 0;border-top:1px solid var(--line)}.ev time{color:var(--dim);margin-right:8px}
.browse{max-height:260px;overflow:auto;border:1px solid var(--line);border-radius:8px;margin:8px 0}.browse div{padding:6px 10px;cursor:pointer}.browse div:hover{background:var(--bg)}
#err{position:fixed;bottom:16px;left:50%;transform:translateX(-50%);background:var(--bad);color:#fff;padding:10px 16px;border-radius:8px;display:none;max-width:90%}
#alpha{position:fixed;inset:0;z-index:5;background:var(--bg);overflow:auto;padding:12vh 20px 20px}#alpha[hidden]{display:none}#alpha .card{max-width:560px;margin:0 auto}
#alpha h2{font-size:20px;margin:0 0 12px}#alphaBar{background:var(--warn);color:var(--bg);text-align:center;font-size:13px;padding:4px 12px}
</style></head><body>
<div id="alpha" role="dialog" aria-modal="true" aria-labelledby="alphaT" hidden><div class="card"><h2 id="alphaT"></h2><div id="alphaB"></div><button class="b" id="alphaOk">I understand and accept</button></div></div>
<div id="alphaBar"></div>
<header><div><h1>Proto-link</h1><div class="sub" id="srv"></div></div>
<nav><button data-p="phones" class="on">Phones</button><button data-p="storage">Storage</button><button data-p="videos">Videos</button><button data-p="activity">Activity</button></nav></header>
<main>
<div class="card" id="alerts" hidden></div>
<div class="card" id="newV" hidden><div class="row"><div class="t"><b id="newVT"></b><span>The page says what is new and how to install it. Your backups and settings stay.</span></div><a class="b" id="newVA" target="_blank" rel="noopener noreferrer">Open the page</a></div></div>
<section id="phones" class="on">
 <div class="card"><h2>Pair a phone</h2><p class="d">Install Proto-link on the phone, join the same Wi-Fi as this server, then scan the code.</p>
  <label class="sw"><input type="checkbox" id="pairRestore"> This is a new phone that should restore another phone's backup</label>
  <div style="margin-top:10px"><button class="b" id="pairBtn">Show pairing code</button></div><div id="qr"></div></div>
 <div class="card"><h2>Paired phones</h2><div id="devs"></div></div>
</section>
<section id="storage">
 <div class="card"><h2>Backup locations</h2><p class="d">Folders on your drives or datasets. Each gets a small marker file so an unmounted drive is never mistaken for an empty one.</p><div id="locs"></div>
  <div style="margin-top:12px"><input type="text" id="locPath" placeholder="/backups/pool1"><div class="browse" id="browse"></div>
  <div style="display:flex;gap:8px"><input type="text" id="locLabel" placeholder="Name (optional)" style="flex:1"><button class="b" id="addLoc">Add location</button></div></div></div>
 <div class="card"><h2>Where each kind of data goes</h2><p class="d">"Automatic" uses the first location with room. If a location is offline or full, the next one is used.</p><div id="cats"></div></div>
 <div class="card"><h2>Encryption</h2><p class="d">A lost or stolen backup drive then shows neither the files nor their names. The key is kept in this server's settings folder (/config), so put that on another disk than the backups. If the server is gone and the password is lost, nobody can open the backup.</p>
  <div class="row"><div class="t"><b>Encrypt backups</b><span id="enc"></span></div><button class="x" id="encOff">Turn off</button><button class="g" id="encBtn"></button></div>
  <form id="encForm" hidden><input type="text" name="username" value="Backup drives" autocomplete="username" hidden><input type="password" id="encP1" autocomplete="new-password" placeholder="Password (at least 10 characters)"><input type="password" id="encP2" autocomplete="new-password" placeholder="Repeat the password"><p class="d">Write it down and keep it in a safe place, away from this server.</p><button class="b" id="encGo">Save</button></form></div>
 <div class="card"><h2>Safety</h2><div class="row"><div class="t"><b>Mirror</b><span>Keep a second copy of everything on another location</span></div><select id="mirror"></select></div>
  <div class="row"><div class="t"><b>Keep free on each drive (GB)</b></div><input type="number" id="minfree" min="0" style="width:90px"></div>
  <div class="row"><div class="t"><b>Warn after days without a backup</b><span>Also when the mirror drive isn't connected that long. 0 = never</span></div><input type="number" id="warnDays" min="0" max="365" style="width:90px"></div>
  <div class="row"><div class="t"><b>Keep older versions</b><span>When a file changes on the phone, keep the previous version</span></div><input type="checkbox" id="keepv"></div>
  <div class="row"><div class="t"><b>Tell me about new versions</b><span>Asks GitHub once a day. Nothing about you is sent.</span></div><input type="checkbox" id="upd"></div>
  <div class="row"><div class="t"><b>Backup check</b><span id="check"></span></div><button class="g" id="checkNow">Check now</button></div></div>
</section>
<section id="videos">
 <div class="card"><h2>Phone-sized video copies</h2><p class="d">Large videos are kept here in full quality, and the phone gets a smaller copy back.</p>
  <div class="row"><div class="t"><b>Make phone-sized copies</b></div><input type="checkbox" id="tcOn"></div>
  <div class="row"><div class="t"><b>Encoder</b><span id="caps"></span></div><select id="tcEnc"></select></div>
  <div class="row"><div class="t"><b>Format</b></div><select id="tcCodec"></select></div>
  <div class="row"><div class="t"><b>Resolution</b></div><select id="tcH"><option value="720">720p</option><option value="1080">1080p</option><option value="1440">1440p</option></select></div>
  <div class="row"><div class="t"><b>Quality</b></div><select id="tcQ"></select></div>
  <div class="row"><div class="t"><b>Keep the copies</b><span>Lets a new phone be restored with small videos (about 10% extra space)</span></div><input type="checkbox" id="tcKeep"></div>
  <div class="row"><div class="t"><b>Status</b><span id="tcStat"></span></div><button class="g" id="retry">Retry failed</button><button class="g" id="detect">Detect GPU</button></div></div>
</section>
<section id="activity"><div class="card"><h2>Activity</h2><div id="events"></div></div></section>
</main><div id="err"></div>
<script>
const $=s=>document.querySelector(s);let S=null,pairTimer=null,encAct="on";
const human=n=>{const u=["B","KB","MB","GB","TB"];let i=0;while(n>=1000&&i<4){n/=1000;i++}return (i<2?n.toFixed(0):n.toFixed(1))+" "+u[i]};
const when=t=>t?new Date(t*1000).toLocaleString():"never";
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
function err(m){const e=$("#err");e.textContent=m;e.style.display="block";clearTimeout(err.t);err.t=setTimeout(()=>e.style.display="none",6000)}
async function api(path,body){const r=await fetch("api/"+path,body===undefined?{}:{method:"POST",headers:{"Content-Type":"application/json","X-Homebound":"1"},body:JSON.stringify(body)});
 const j=await r.json().catch(()=>({}));if(!r.ok){err(j.message||("Error "+r.status));throw new Error(j.message)}return j}
document.querySelectorAll("nav button").forEach(b=>b.onclick=()=>{document.querySelectorAll("nav button,section").forEach(x=>x.classList.remove("on"));b.classList.add("on");$("#"+b.dataset.p).classList.add("on")});
function opts(sel,list,cur,labels){sel.innerHTML=list.map((v,i)=>`<option value="${esc(v)}"${v==cur?" selected":""}>${esc(labels?labels[i]:v)}</option>`).join("")}
function render(){const s=S;$("#alpha").hidden=s.alpha.accepted;$("#alphaT").textContent=s.alpha.title;$("#alphaBar").textContent=s.alpha.short;
 if(!$("#alphaB").children.length)$("#alphaB").innerHTML=s.alpha.text.map(t=>`<p>${esc(t)}</p>`).join("");
 $("#alerts").hidden=!s.alerts.length;$("#alerts").innerHTML=`<h2>Needs attention</h2>`+s.alerts.map(a=>`<div class="row"><div class="t"><b class="${a.level=="error"?"bad":"warn"}">${esc(a.title)}</b><span>${esc(a.text)}</span></div></div>`).join("");
 $("#newV").hidden=!s.updates.version;$("#newVT").textContent=`${s.app.name} ${s.updates.version} is out`;$("#newVA").href=s.updates.page;$("#upd").checked=s.updates.enabled;
 $("#srv").textContent=`${s.server.name} · ${s.server.running?"listening on "+(s.server.addresses.join(", ")||"?")+" port "+s.server.port:(s.server.error||"not running")} · v${s.app.version}`;
 $("#devs").innerHTML=s.devices.length?s.devices.map(d=>{const a=d.active&&d.session;const sub=(a?`Backing up now… ${d.session.files} files (${human(d.session.bytes)})`:`Last backup: ${when(d.last_backup_finished)}${d.last_backup_status&&d.last_backup_status!="ok"?" ("+d.last_backup_status+")":""}`)+`\n${d.files.toLocaleString()} files · ${human(d.bytes)}`+(d.saved_on_phone?` · ${human(d.saved_on_phone)} freed on the phone`:"")+(d.model?`\n${d.model} · ${d.os||""} · seen ${when(d.last_seen)}`:"");
  return `<div class="row"><div class="t"><b>${esc(d.name)}</b><span>${esc(sub)}</span><label class="sw"><input type="checkbox" data-ra="${d.id}"${d.restore_access?" checked":""}> May restore other phones' backups</label></div><button class="x" data-rm="${d.id}" data-n="${esc(d.name)}">Unpair</button></div>`}).join(""):'<p class="d">No phones yet.</p>';
 document.querySelectorAll("[data-ra]").forEach(c=>c.onchange=()=>api(`devices/${c.dataset.ra}/restore-access`,{allowed:c.checked}).then(load));
 document.querySelectorAll("[data-rm]").forEach(b=>b.onclick=()=>{if(confirm(`Unpair ${b.dataset.n}? Its backed-up files stay on the drives.`))api(`devices/${b.dataset.rm}/remove`,{}).then(load)});
 $("#locs").innerHTML=s.locations.length?s.locations.map(l=>{const used=l.total?(1-l.free/l.total)*100:0;return `<div class="row"><div class="t"><b>${esc(l.label)}</b><span>${esc(l.path)}\n${l.online?`<span class="ok">Online</span> · ${human(l.free)} free of ${human(l.total)}`:`<span class="bad">Offline</span> · ${esc(l.reason)}`}</span>${l.online?`<div class="bar"><i style="width:${used.toFixed(0)}%"></i></div>`:""}</div><button class="x" data-rl="${l.id}" data-n="${esc(l.label)}">Remove</button></div>`}).join(""):'<p class="warn">No backup location yet - phones can\'t back up until you add one.</p>';
 document.querySelectorAll("[data-rl]").forEach(b=>b.onclick=()=>{if(confirm(`Stop using ${b.dataset.n}? Files already on it are kept.`))api(`locations/${b.dataset.rl}/remove`,{}).then(load)});
 const ids=["auto",...s.locations.map(l=>l.id)],names=["Automatic",...s.locations.map(l=>l.label)];
 $("#cats").innerHTML=Object.entries(s.categories).map(([k,v])=>`<div class="row"><div class="t"><b>${esc(v)}</b></div><select data-cat="${k}"></select></div>`).join("");
 document.querySelectorAll("[data-cat]").forEach(sel=>{opts(sel,ids,s.category_locations[sel.dataset.cat]||"auto",names);sel.onchange=()=>api("assign",{category:sel.dataset.cat,location:sel.value}).then(load)});
 opts($("#mirror"),["",...s.locations.map(l=>l.id)],s.mirror_location||"",["Off",...s.locations.map(l=>l.label)]);
 if(document.activeElement!==$("#minfree"))$("#minfree").value=s.min_free_gb;$("#keepv").checked=s.keep_versions;
 if(document.activeElement!==$("#warnDays"))$("#warnDays").value=s.warn_after_days;
 $("#check").textContent=s.check.summary;$("#check").className=s.check.bad?"warn":"";$("#checkNow").disabled=s.check.forced;
 const en=s.encryption;encAct=en.locked?"unlock":en.on?"password":"on";$("#enc").textContent=en.summary;$("#enc").className=en.locked?"bad":"";$("#encOff").hidden=!en.on;$("#encBtn").disabled=!en.available;
 $("#encBtn").textContent={unlock:"Enter password",password:"Change password",on:"Turn on"}[encAct];$("#encP2").hidden=encAct=="unlock";
 const t=s.transcode;$("#tcOn").checked=t.enabled;$("#tcKeep").checked=t.keep_small_copies;opts($("#tcEnc"),s.choices.encoder,t.encoder,["Automatic","VA-API (Intel/AMD GPU)","NVENC (NVIDIA GPU)","CPU"]);
 opts($("#tcCodec"),s.choices.codec,t.codec,["HEVC (smaller)","H.264 (most compatible)"]);opts($("#tcQ"),s.choices.quality,t.quality,["High","Balanced","Small"]);$("#tcH").value=String(t.target_height);
 const ts=s.transcoder,c=ts.caps||{};$("#caps").textContent=c.error?c.error:`GPU: ${Object.values(c.vaapi||{}).some(x=>x)?"VA-API ✓ ":""}${Object.values(c.nvenc||{}).some(x=>x)?"NVENC ✓":""}`||"no GPU encoder found (CPU is used)";
 const n=ts.counts||{};$("#tcStat").textContent=(ts.current?`Working on ${ts.current.path.split("/").pop()} (${Math.round((ts.current.progress||0)*100)}%) · `:"")+`${n.queued||0} queued · ${(n.done||0)+(n.delivered||0)} done · ${n.failed||0} failed`;
 $("#events").innerHTML=s.events.map(e=>`<div class="ev"><time>${new Date(e.ts*1000).toLocaleString()}</time><span class="${e.level=="error"?"bad":e.level=="warning"?"warn":""}">${esc(e.device?e.device+": ":"")}${esc(e.message)}</span></div>`).join("")}
async function load(){try{S=await api("state");render()}catch(e){}}
async function browse(p){try{const j=await api("browse?path="+encodeURIComponent(p));$("#locPath").value=j.path;
 $("#browse").innerHTML=(j.parent?`<div data-d="${esc(j.parent)}">⬑ ..</div>`:"")+j.dirs.map(d=>`<div data-d="${esc((j.path.endsWith("/")?j.path:j.path+"/")+d)}">📁 ${esc(d)}</div>`).join("");
 document.querySelectorAll("[data-d]").forEach(x=>x.onclick=()=>browse(x.dataset.d))}catch(e){}}
$("#addLoc").onclick=()=>api("locations",{path:$("#locPath").value,label:$("#locLabel").value}).then(()=>{$("#locLabel").value="";load()});
$("#mirror").onchange=()=>api("mirror",{location:$("#mirror").value}).then(load);
$("#minfree").onchange=()=>api("settings",{min_free_gb:+$("#minfree").value}).then(load);
$("#warnDays").onchange=()=>api("settings",{warn_after_days:+$("#warnDays").value}).then(load);
$("#checkNow").onclick=()=>api("check",{}).then(load);
$("#encBtn").onclick=()=>{$("#encForm").hidden=!$("#encForm").hidden;$("#encP1").focus()};
$("#encForm").onsubmit=e=>{e.preventDefault();const p=$("#encP1").value;if(encAct!="unlock"&&p!==$("#encP2").value)return err("The passwords are different.");
 $("#encGo").disabled=true;api("encryption",{action:encAct,password:p}).then(()=>{$("#encForm").reset();$("#encForm").hidden=true;load()},()=>{}).finally(()=>$("#encGo").disabled=false)};
$("#encOff").onclick=()=>{if(confirm("Turn off encryption? Everything on the backup drives will be readable for whoever has them."))api("encryption",{action:"off"}).then(load)};
$("#upd").onchange=()=>api("settings",{check_updates:$("#upd").checked}).then(load);
$("#keepv").onchange=()=>api("settings",{keep_versions:$("#keepv").checked}).then(load);
const tc=()=>api("settings",{transcode:{enabled:$("#tcOn").checked,keep_small_copies:$("#tcKeep").checked,encoder:$("#tcEnc").value,codec:$("#tcCodec").value,quality:$("#tcQ").value,target_height:+$("#tcH").value}}).then(load);
["#tcOn","#tcKeep","#tcEnc","#tcCodec","#tcQ","#tcH"].forEach(i=>$(i).onchange=tc);
$("#alphaOk").onclick=()=>api("accept-alpha",{}).then(load);
$("#retry").onclick=()=>api("transcodes/retry",{}).then(load);$("#detect").onclick=()=>api("encoders/detect",{}).then(load);
$("#pairBtn").onclick=async()=>{const p=await api("pair",{restore:$("#pairRestore").checked});const known=new Map(S.devices.map(d=>[d.id,d.paired_at]));
 const tick=()=>{const left=Math.max(0,Math.round(p.expires-Date.now()/1000));const fresh=S.devices.find(d=>known.get(d.id)!==d.paired_at);
  if(fresh){$("#qr").innerHTML=`<p class="ok">Paired with ${esc(fresh.name)}${known.has(fresh.id)||fresh.files?" again. Its backup continues":""}.</p>`;clearInterval(pairTimer);return}
  if(!left){$("#qr").innerHTML='<p class="d">The code expired.</p>';clearInterval(pairTimer);return}
  $("#qrleft").textContent=`Valid for ${Math.floor(left/60)}:${String(left%60).padStart(2,"0")}`};
 $("#qr").innerHTML=`${p.svg||""}<div id="qrleft" class="d"></div><details><summary class="d">Can't scan? Paste this code into the app</summary><code>${esc(p.uri)}</code></details>`+(p.addresses.length?"":'<p class="warn">The server reports no LAN address. With Docker, use host networking.</p>');
 clearInterval(pairTimer);pairTimer=setInterval(tick,1000);tick()};
load();setInterval(load,3000);browse("/");
</script></body></html>
"""
