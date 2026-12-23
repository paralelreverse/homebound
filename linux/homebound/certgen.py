"""Self-signed TLS certificate generation without third-party dependencies.

The server identity is a long-lived RSA-2048 key with a self-signed X.509
certificate.  Phones never rely on the certificate chain: during pairing they
receive the SHA-256 fingerprint of this certificate (inside the QR code) and
pin it.  The TLS session itself (key exchange, encryption) is done entirely by
OpenSSL through Python's ``ssl`` module; this module only has to produce a
valid key + certificate pair once, on first start.
"""

from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import os
import secrets
import ssl
from pathlib import Path

# ---------------------------------------------------------------- primes / RSA

_SMALL_PRIMES: list[int] = []


def _small_primes(limit: int = 2000) -> list[int]:
    if not _SMALL_PRIMES:
        sieve = bytearray([1]) * limit
        sieve[0] = sieve[1] = 0
        for i in range(2, int(limit ** 0.5) + 1):
            if sieve[i]:
                sieve[i * i::i] = bytearray(len(sieve[i * i::i]))
        _SMALL_PRIMES.extend(i for i, v in enumerate(sieve) if v)
    return _SMALL_PRIMES


def _is_probable_prime(n: int, rounds: int = 40) -> bool:
    if n < 2:
        return False
    for p in _small_primes():
        if n % p == 0:
            return n == p
    d, s = n - 1, 0
    while d % 2 == 0:
        d //= 2
        s += 1
    for _ in range(rounds):
        a = secrets.randbelow(n - 3) + 2
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(s - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _random_prime(bits: int, e: int) -> int:
    while True:
        # top two bits set so that p*q has exactly 2*bits bits
        cand = secrets.randbits(bits) | (0b11 << (bits - 2)) | 1
        if (cand - 1) % e == 0:
            continue
        if _is_probable_prime(cand):
            return cand


def generate_rsa_key(bits: int = 2048) -> dict:
    e = 65537
    while True:
        p = _random_prime(bits // 2, e)
        q = _random_prime(bits // 2, e)
        if p == q:
            continue
        n = p * q
        if n.bit_length() != bits:
            continue
        lam = (p - 1) * (q - 1) // _gcd(p - 1, q - 1)
        d = pow(e, -1, lam)
        if p < q:
            p, q = q, p
        return {
            "n": n, "e": e, "d": d, "p": p, "q": q,
            "dp": d % (p - 1), "dq": d % (q - 1), "qinv": pow(q, -1, p),
        }


def _gcd(a: int, b: int) -> int:
    while b:
        a, b = b, a % b
    return a


# ------------------------------------------------------------------------ DER

def _len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _tlv(tag: int, content: bytes) -> bytes:
    return bytes([tag]) + _len(len(content)) + content


def _int(v: int) -> bytes:
    b = v.to_bytes(max(1, (v.bit_length() + 8) // 8), "big")  # keeps sign bit clear
    return _tlv(0x02, b)


def _seq(*items: bytes) -> bytes:
    return _tlv(0x30, b"".join(items))


def _set(*items: bytes) -> bytes:
    return _tlv(0x31, b"".join(items))


def _oid(dotted: str) -> bytes:
    parts = [int(x) for x in dotted.split(".")]
    out = bytearray([40 * parts[0] + parts[1]])
    for p in parts[2:]:
        chunk = [p & 0x7F]
        p >>= 7
        while p:
            chunk.append(0x80 | (p & 0x7F))
            p >>= 7
        out.extend(reversed(chunk))
    return _tlv(0x06, bytes(out))


def _null() -> bytes:
    return b"\x05\x00"


def _bitstring(data: bytes) -> bytes:
    return _tlv(0x03, b"\x00" + data)


def _octets(data: bytes) -> bytes:
    return _tlv(0x04, data)


def _utf8(s: str) -> bytes:
    return _tlv(0x0C, s.encode("utf-8"))


def _time(t: _dt.datetime) -> bytes:
    if t.year < 2050:
        return _tlv(0x17, t.strftime("%y%m%d%H%M%SZ").encode())
    return _tlv(0x18, t.strftime("%Y%m%d%H%M%SZ").encode())


def _explicit(n: int, content: bytes) -> bytes:
    return _tlv(0xA0 + n, content)


OID_RSA = "1.2.840.113549.1.1.1"
OID_SHA256_RSA = "1.2.840.113549.1.1.11"
OID_CN = "2.5.4.3"
OID_ORG = "2.5.4.10"
_SHA256_DIGESTINFO = bytes.fromhex("3031300d060960864801650304020105000420")


def _name(common_name: str) -> bytes:
    return _seq(
        _set(_seq(_oid(OID_ORG), _utf8("Mobile Link"))),
        _set(_seq(_oid(OID_CN), _utf8(common_name))),
    )


def _sign(key: dict, message: bytes) -> bytes:
    k = (key["n"].bit_length() + 7) // 8
    t = _SHA256_DIGESTINFO + hashlib.sha256(message).digest()
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    m = int.from_bytes(em, "big")
    # CRT signing
    s1 = pow(m, key["dp"], key["p"])
    s2 = pow(m, key["dq"], key["q"])
    h = (key["qinv"] * (s1 - s2)) % key["p"]
    s = s2 + h * key["q"]
    assert pow(s, key["e"], key["n"]) == m
    return s.to_bytes(k, "big")


def make_self_signed(common_name: str, key: dict, years: int = 30) -> bytes:
    """Return the DER encoding of a self-signed v3 certificate."""
    now = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0)
    not_before = now - _dt.timedelta(days=1)
    not_after = now.replace(year=now.year + years)
    alg = _seq(_oid(OID_SHA256_RSA), _null())
    spki = _seq(_seq(_oid(OID_RSA), _null()), _bitstring(_seq(_int(key["n"]), _int(key["e"]))))
    extensions = _seq(
        # basicConstraints: CA=false (critical)
        _seq(_oid("2.5.29.19"), b"\x01\x01\xff", _octets(_seq())),
        # keyUsage: digitalSignature, keyEncipherment (critical)
        _seq(_oid("2.5.29.15"), b"\x01\x01\xff", _octets(_tlv(0x03, b"\x05\xa0"))),
        # extendedKeyUsage: serverAuth
        _seq(_oid("2.5.29.37"), _octets(_seq(_oid("1.3.6.1.5.5.7.3.1")))),
    )
    serial = secrets.randbits(120) | (1 << 119)
    tbs = _seq(
        _explicit(0, _int(2)),
        _int(serial),
        alg,
        _name(common_name),
        _seq(_time(not_before), _time(not_after)),
        _name(common_name),
        spki,
        _explicit(3, extensions),
    )
    return _seq(tbs, alg, _bitstring(_sign(key, tbs)))


def private_key_pkcs8(key: dict) -> bytes:
    rsa = _seq(*(_int(v) for v in (0, key["n"], key["e"], key["d"], key["p"],
                                   key["q"], key["dp"], key["dq"], key["qinv"])))
    return _seq(_int(0), _seq(_oid(OID_RSA), _null()), _octets(rsa))


def _pem(label: str, der: bytes) -> str:
    b64 = base64.b64encode(der).decode()
    lines = [b64[i:i + 64] for i in range(0, len(b64), 64)]
    return f"-----BEGIN {label}-----\n" + "\n".join(lines) + f"\n-----END {label}-----\n"


# ------------------------------------------------------------------ public API

def fingerprint_of_pem(cert_pem: str) -> str:
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert_pem)).hexdigest()


def ensure_certificate(directory: Path, common_name: str = "Mobile Link server") -> tuple[Path, Path, str]:
    """Create (once) and return (cert_path, key_path, sha256_fingerprint_hex)."""
    directory.mkdir(parents=True, exist_ok=True)
    cert_path = directory / "server-cert.pem"
    key_path = directory / "server-key.pem"
    if not (cert_path.exists() and key_path.exists()):
        key = generate_rsa_key(2048)
        der = make_self_signed(common_name, key)
        tmp_key = key_path.with_suffix(".tmp")
        fd = os.open(tmp_key, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(_pem("PRIVATE KEY", private_key_pkcs8(key)))
        os.replace(tmp_key, key_path)
        cert_path.write_text(_pem("CERTIFICATE", der))
    fp = fingerprint_of_pem(cert_path.read_text())
    return cert_path, key_path, fp


def server_ssl_context(cert_path: Path, key_path: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(cert_path), str(key_path))
    return ctx
