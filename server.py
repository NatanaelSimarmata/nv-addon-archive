#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Internet Archive — server addon NovarioN.
# Protokol addon: GET /manifest.json · GET /search?q=..&quality=.. · GET /stream/{id}
# Katalog legal tanpa akun: netlabels, etree, audio_music. Header penyokong diverifikasi Range.
# Hanya pustaka standar Python 3. Tidak ada dependensi eksternal, tidak ada kode di HP.

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import concurrent.futures as _cf

NAME = "Internet Archive"
UA = "nv-addon/1.0 (NovarioN)"

# Host header tidak dipercaya mentah: hanya bentuk host/IP + port opsional dipakai.
HOST_RE = re.compile(r"^[A-Za-z0-9._\-\[\]]{1,100}(?::\d{1,5})?$")

CLS = ["low", "high", "lossless", "hires", "master"]
CLS_LABEL = {
    "low": "Lossy rendah (96-128 kbps)",
    "high": "Lossy tinggi (192-320 kbps)",
    "lossless": "Lossless CD (16-bit/44.1 kHz)",
    "hires": "Hi-Res (24-bit/48 kHz+)",
    "master": "Master (DSD/32-bit/352 kHz+)",
}

CFG = {}
LAST_ERR = []
STATE = {}
LOCK = threading.Lock()


def note_err(msg, *extra):
    s = " ".join(str(x) for x in (msg,) + extra)
    LAST_ERR.append(s)
    del LAST_ERR[:-40]


def log(*a):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), " ".join(str(x) for x in a)), flush=True)


def _base_dir():
    env = os.environ.get("NVADDON_DIR")
    if env:
        return env
    return os.path.dirname(os.path.abspath(__file__))


def load_cfg(path=None):
    global CFG
    cfg = dict(DEFAULTS)
    p = path or os.path.join(_base_dir(), cfg.get("config", "config.json"))
    try:
        with open(p, encoding="utf-8") as f:
            js = json.load(f)
        if isinstance(js, dict):
            cfg.update(js)
    except FileNotFoundError:
        note_err("config.json tidak ditemukan (%s); memakai nilai default" % p)
    except Exception as ex:
        note_err("config.json tidak terbaca: %r" % ex)
    cfg["config_path"] = p
    CFG = cfg
    return cfg


def _cfg_get(k, d=None):
    v = CFG.get(k)
    return d if v is None else v


# --------------------------------------------------- tiket akses berkas
def _ticket_make(secret, tid, minutes=None):
    """Tiket singkat untuk satu id: token tetap TIDAK pernah masuk URL.

    URL berkas yang dikirim ke NovarioN bisa tercatat di log/perantara, jadi
    yang ditempel di URL hanya tiket sementara (HMAC), bukan token tetap.
    """
    if not secret:
        return ""
    exp = int(time.time()) + int(minutes or CFG.get("ticket_minutes", 15)) * 60
    mac = hmac.new(secret.encode("utf-8"),
                   ("%s|%d" % (tid, exp)).encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return "%d.%s" % (exp, mac)


def _ticket_ok(secret, tid, k):
    if not (secret and k and "." in k):
        return False
    exp, _sep, mac = k.partition(".")
    if not exp.isdigit() or int(exp) < int(time.time()):
        return False
    want = hmac.new(secret.encode("utf-8"),
                    ("%s|%s" % (tid, exp)).encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(mac, want)


def _access_qs(eid):
    """Query akses untuk URL berkas: tiket singkat, bukan token tetap."""
    tok = (CFG.get("token") or "").strip()
    if not tok:
        return ""
    return "?k=" + urllib.parse.quote(_ticket_make(tok, eid))


def _cd_value(name, kind="inline"):
    """Content-Disposition aman: tanpa CR/LF/kutip liar, + filename* RFC 5987."""
    base = os.path.basename(str(name or "")) or "audio"
    safe = re.sub(r"[^A-Za-z0-9._\- ]", "_", base)[:120] or "audio"
    return "%s; filename=\"%s\"; filename*=UTF-8''%s" % (kind, safe, urllib.parse.quote(base, safe=""))


def _cache_put(cache, lock, key, val, ttl=None, maxn=None):
    """Simpan ke cache dengan TTL + batas jumlah entri (yang terlama dibuang)."""
    ttl = float(ttl if ttl is not None else CFG.get("cache_ttl_minutes", 30) * 60)
    maxn = int(maxn if maxn is not None else CFG.get("cache_max", 300))
    now = time.time()
    with lock:
        cache[key] = (now, val)
        for k in [k for k, v in list(cache.items()) if now - v[0] > ttl]:
            cache.pop(k, None)
        if len(cache) > maxn:
            for k in sorted(cache, key=lambda k: cache[k][0])[:len(cache) - maxn]:
                cache.pop(k, None)
    return val


# ------------------------------------------------------------------ probe header
# Semua kelas audio dihitung dari header berkas nyata (magic + struktur), bukan klaim.

MAGIC_LOSSLESS = (b"fLaC", b"RIFF", b"FORM", b"DSD ", b"FRM8", b"ftyp")


def _x80(b):
    """80-bit extended float (sample rate AIFF)."""
    if len(b) < 10:
        return 0.0
    sign = b[0] >> 7
    exp = ((b[0] & 0x7F) << 8) | b[1]
    mant = int.from_bytes(b[2:10], "big")
    if exp == 0 and mant == 0:
        return 0.0
    v = float(mant) * (2.0 ** (exp - 16383 - 63))
    return -v if sign else v


def _syncsafe(b):
    return (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]


def _mp3_frame(b, off):
    """Cari frame sync pertama -> (kbps, rate, channels)."""
    i = off
    n = len(b)
    rate_tbl = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}
    br_l3 = {3: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
             2: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)}
    while i + 4 <= n:
        h = b[i:i + 4]
        if h[0] == 0xFF and (h[1] & 0xE0) == 0xE0:
            ver = (h[1] >> 5) & 0x03
            layer = (h[1] >> 1) & 0x03
            brx = (h[2] >> 4) & 0x0F
            srx = (h[2] >> 2) & 0x03
            if ver != 1 and layer == 1 and 0 < brx < 15 and srx != 3:
                kbps = br_l3.get(3 if ver == 3 else 2, br_l3[2])[brx]
                rate = rate_tbl.get(ver, rate_tbl[3])[srx]
                ch = 1 if ((h[3] >> 6) & 0x03) == 3 else 2
                return kbps, rate, ch
        i += 1
    return None


def probe_bytes(data, total=None):
    """Baca header -> {"container","codec","bits","rate","kbps","channels","dsd","duration"}."""
    if not data:
        return None
    b = data
    info = {"container": None, "codec": None, "bits": None, "rate": None, "kbps": None,
            "channels": None, "dsd": False, "duration": None, "bytes": total, "verified": True}

    if b[:4] == b"fLaC":
        info["container"] = info["codec"] = "FLAC"
        off = 4
        while off + 4 <= len(b):
            head = b[off]
            btype = head & 0x7F
            blen = int.from_bytes(b[off + 1:off + 4], "big")
            if btype == 0 and off + 4 + 34 <= len(b):
                s = b[off + 4:off + 4 + 34]
                rate = (s[10] << 12) | (s[11] << 4) | (s[12] >> 4)
                ch = ((s[12] >> 1) & 0x07) + 1
                bits = (((s[12] & 0x01) << 4) | (s[13] >> 4)) + 1
                tot = ((s[13] & 0x0F) << 32) | (s[14] << 24) | (s[15] << 16) | (s[16] << 8) | s[17]
                if rate:
                    info["rate"] = rate
                info["channels"] = ch
                info["bits"] = bits
                if rate and tot:
                    info["duration"] = round(tot / float(rate), 2)
                break
            if head >> 7:
                break
            off += 4 + blen

    elif b[:4] == b"RIFF" and b[8:12] == b"WAVE":
        info["container"] = "WAV"
        info["codec"] = "PCM"
        off = 12
        dsize = None
        byte_rate = None
        while off + 8 <= len(b):
            cid = b[off:off + 4]
            csz = int.from_bytes(b[off + 4:off + 8], "little")
            if cid == b"fmt " and off + 8 + 16 <= len(b):
                s = b[off + 8:off + 8 + 16]
                fmt = int.from_bytes(s[0:2], "little")
                ch = int.from_bytes(s[2:4], "little")
                rate = int.from_bytes(s[4:8], "little")
                byte_rate = int.from_bytes(s[8:12], "little")
                bits = int.from_bytes(s[14:16], "little")
                info.update({"channels": ch or None, "rate": rate or None, "bits": bits or None})
                if fmt == 3:
                    info["codec"] = "PCM-F32"
                elif fmt == 0xFFFE:
                    info["codec"] = "PCM"
                if byte_rate:
                    info["kbps"] = int(byte_rate / 1000.0)
            elif cid == b"data":
                dsize = csz
            if csz <= 0:
                break
            off += 8 + csz + (csz & 1)
        if byte_rate and dsize:
            info["duration"] = round(dsize / float(byte_rate), 2)

    elif b[:4] == b"FORM" and b[8:12] in (b"AIFF", b"AIFC"):
        info["container"] = "AIFF"
        info["codec"] = "PCM"
        off = 12
        while off + 8 <= len(b):
            cid = b[off:off + 4]
            csz = int.from_bytes(b[off + 4:off + 8], "big")
            if cid == b"COMM" and off + 8 + 18 <= len(b):
                s = b[off + 8:off + 8 + 18]
                ch = int.from_bytes(s[0:2], "big")
                frames = int.from_bytes(s[2:6], "big")
                bits = int.from_bytes(s[6:8], "big")
                rate = _x80(s[8:18])
                info.update({"channels": ch or None, "bits": bits or None})
                if rate:
                    info["rate"] = int(round(rate))
                    if frames:
                        info["duration"] = round(frames / rate, 2)
            off += 8 + csz + (csz & 1)

    elif b[:4] == b"DSD ":
        info.update({"container": "DSF", "codec": "DSD", "dsd": True, "bits": 1})
        try:
            # DSF: chunk "DSD " (28 B) lalu "fmt " — berkas nyata menaruh "fmt " di
            # offset 28; sebagian penulis di offset 32. Keduanya diterima, medan
            # dihitung relatif terhadap posisi "fmt ".
            fmt_at = None
            if b[28:32] == b"fmt ":
                fmt_at = 28
            elif b[32:36] == b"fmt ":
                fmt_at = 32
            if fmt_at is not None and len(b) >= fmt_at + 52:
                f = fmt_at + 12
                ch = int.from_bytes(b[f + 12:f + 16], "little")
                rate = int.from_bytes(b[f + 16:f + 20], "little")
                cnt = int.from_bytes(b[f + 24:f + 32], "little")
                info["channels"] = ch or None
                info["rate"] = rate or None
                if rate and cnt:
                    info["duration"] = round(cnt / float(rate), 2)
        except Exception:
            pass

    elif b[:4] == b"FRM8":
        if b[12:16] == b"DSD ":
            info.update({"container": "DFF", "codec": "DSD", "dsd": True, "bits": 1})
            rate = None
            ch = None
            dsz = None
            off = 16
            while off + 12 <= len(b):
                cid = b[off:off + 4]
                csz = int.from_bytes(b[off + 4:off + 12], "big")
                if cid == b"PROP":
                    inner = off + 12
                    stop = min(len(b), off + 12 + csz)
                    j = inner + 4
                    while j + 12 <= stop:
                        iid = b[j:j + 4]
                        isz = int.from_bytes(b[j + 4:j + 12], "big")
                        if iid == b"FS  " and j + 16 <= stop:
                            rate = int.from_bytes(b[j + 12:j + 16], "big")
                        elif iid == b"CHNL" and j + 14 <= stop:
                            ch = int.from_bytes(b[j + 12:j + 14], "big")
                        if isz <= 0:
                            break
                        j += 12 + isz
                elif cid == b"DSD ":
                    dsz = csz
                if csz <= 0:
                    break
                off += 12 + csz
            if not rate:
                pos = 0
                while True:
                    k = b.find(b"FS  ", pos)
                    if k < 0:
                        break
                    if k + 16 <= len(b):
                        r = int.from_bytes(b[k + 12:k + 16], "big")
                        if r in (2822400, 5644800, 11289600, 22579200) or 8000 <= r <= 384000:
                            rate = r
                            break
                    pos = k + 1
            if rate:
                info["rate"] = rate
            if ch:
                info["channels"] = ch
            if dsz and rate and ch:
                info["duration"] = round(dsz * 8.0 / (rate * ch), 2)

    elif b[4:8] == b"ftyp":
        info["container"] = "M4A"
        head = b[:16384]
        if b"alac" in head:
            info["codec"] = "ALAC"
        elif b"mp4a" in head or b"esds" in head:
            info["codec"] = "AAC"
        else:
            info["codec"] = "M4A"
        k = head.find(b"mvhd")
        if k >= 0 and k + 24 <= len(head):
            ver = head[k + 4]
            try:
                if ver == 0:
                    ts = int.from_bytes(head[k + 16:k + 20], "big")
                    du = int.from_bytes(head[k + 20:k + 24], "big")
                else:
                    ts = int.from_bytes(head[k + 20:k + 24], "big")
                    du = int.from_bytes(head[k + 24:k + 32], "big")
                if ts and du:
                    info["duration"] = round(du / float(ts), 2)
            except Exception:
                pass

    elif b[:3] == b"ID3" or (len(b) > 1 and b[0] == 0xFF and (b[1] & 0xE0) == 0xE0):
        info["container"] = info["codec"] = "MP3"
        start = 0
        if b[:3] == b"ID3":
            try:
                start = 10 + _syncsafe(b[6:10])
            except Exception:
                start = 10
            if len(b) > 5 and (b[5] & 0x10):
                start += 10
        fr = _mp3_frame(b, start)
        if fr:
            kbps, rate, ch = fr
            info.update({"kbps": kbps or None, "rate": rate or None, "channels": ch})
            if total and kbps:
                info["duration"] = round(float(total) * 8 / (kbps * 1000.0), 1)

    elif b[:4] == b"OggS":
        info["container"] = "OGG"
        head = b[:512]
        if b"OpusHead" in head:
            info["codec"] = "Opus"
            k = b.find(b"OpusHead")
            if k >= 0 and k + 16 <= len(b):
                info["channels"] = b[k + 9] or None
                info["rate"] = int.from_bytes(b[k + 12:k + 16], "big") or None
        elif b"vorbis" in head:
            info["codec"] = "Vorbis"
            k = b.find(b"\x01vorbis")
            if k >= 0 and k + 16 <= len(b):
                info["channels"] = b[k + 11] or None
                info["rate"] = int.from_bytes(b[k + 12:k + 16], "little") or None
        elif b"FLAC" in head:
            info["container"] = info["codec"] = "FLAC"
        else:
            info["codec"] = "OGG"

    else:
        return None

    if info["duration"] is not None and info["duration"] <= 0:
        info["duration"] = None
    return info


def probe_file(path, total=None):
    try:
        with open(path, "rb") as f:
            data = f.read(262144)
    except OSError:
        return None
    if total is None:
        try:
            total = os.path.getsize(path)
        except OSError:
            total = None
    return probe_bytes(data, total)


# --------------------------------------------------------------- tag dasar (opsional)

def _vorbis_pairs(blk, k):
    pairs = []
    try:
        if k + 4 > len(blk):
            return pairs
        cnt = int.from_bytes(blk[k:k + 4], "little")
        k += 4
        for _ in range(min(cnt, 128)):
            if k + 4 > len(blk):
                break
            ln = int.from_bytes(blk[k:k + 4], "little")
            k += 4
            s = blk[k:k + ln].decode("utf-8", "replace")
            k += ln
            key, _, val = s.partition("=")
            pairs.append(((key or "").strip().upper(), (val or "").strip()))
    except Exception:
        pass
    return pairs


def tags_of(data):
    """TITLE/ARTIST/ALBUM dari Vorbis Comment (FLAC) atau ID3v2. Tidak wajib berhasil."""
    out = {}
    try:
        if data[:4] == b"fLaC":
            off = 4
            while off + 4 <= len(data):
                head = data[off]
                btype = head & 0x7F
                blen = int.from_bytes(data[off + 1:off + 4], "big")
                if btype == 4:
                    blk = data[off + 4:off + 4 + blen]
                    k = 0
                    if len(blk) >= 4:
                        k = 4 + int.from_bytes(blk[0:4], "little")
                    for key, val in _vorbis_pairs(blk, k):
                        if key in ("TITLE", "ARTIST", "ALBUM") and val:
                            out.setdefault(key.lower(), val)
                    return out
                if head >> 7:
                    break
                off += 4 + blen
        elif data[:3] == b"ID3":
            ver = data[3]
            body = data[10:10 + _syncsafe(data[6:10])]
            k = 0
            while k + 10 <= len(body):
                fid = body[k:k + 4]
                if fid == b"\x00\x00\x00\x00":
                    break
                fsz = _syncsafe(body[k + 4:k + 8]) if ver >= 4 else int.from_bytes(body[k + 4:k + 8], "big")
                raw = body[k + 10:k + 10 + fsz]
                name = {b"TIT2": "title", b"TPE1": "artist", b"TALB": "album"}.get(fid)
                if name and raw:
                    enc = raw[0]
                    txt = raw[1:]
                    if enc == 1:
                        txt = txt.decode("utf-16", "replace")
                    elif enc == 2:
                        txt = txt.decode("utf-16-be", "replace")
                    else:
                        txt = txt.decode("latin-1", "replace")
                    v = txt.strip().strip("\x00").strip()
                    if v:
                        out.setdefault(name, v)
                k += 10 + fsz
    except Exception:
        pass
    return out


# --------------------------------------------------------------- kelas & label

def rank(cls):
    return CLS.index(cls) if cls in CLS else 0


def classify(info, kbps=None):
    if info and info.get("dsd"):
        return "master"
    if info and info.get("bits") and info.get("rate"):
        if info["bits"] >= 32 or info["rate"] >= 352800:
            return "master"
        if info["bits"] >= 24:
            return "hires"
        if info.get("container") in ("FLAC", "WAV", "AIFF") or info.get("codec") == "ALAC":
            return "lossless"
    if info and info.get("codec") == "ALAC":
        return "lossless"
    if info and info.get("container") in ("FLAC", "WAV", "AIFF"):
        return "lossless"
    k = kbps if kbps is not None else (info or {}).get("kbps") or 0
    if (k or 0) >= 192:
        return "high"
    if info and info.get("codec") in ("AAC", "Opus"):
        return "high"
    return "low" if k else "high"


def fmt_of(info, fallback="Audio", kbps=None):
    """Label ringkas untuk medan `format`; NovarioN menyusun detail dari header asli."""
    if not info:
        return fallback
    if info.get("dsd"):
        return info.get("container", "DSF")
    if info.get("container") == "MP3":
        k = kbps or info.get("kbps")
        return "MP3" + (" %d kbps" % int(k) if k else "")
    if info.get("container") == "OGG":
        return info.get("codec", "OGG")
    if info.get("container") == "M4A":
        return info.get("codec", "M4A")
    return info.get("container") or fallback


def mime_of(info):
    c = (info or {}).get("container")
    return {"FLAC": "audio/flac", "WAV": "audio/wav", "AIFF": "audio/aiff",
            "DSF": "audio/x-dsd", "DFF": "audio/x-dsd", "MP3": "audio/mpeg",
            "M4A": "audio/mp4", "OGG": "audio/ogg"}.get(c, "application/octet-stream")


def kbps_of(info):
    if not info:
        return None
    k = info.get("kbps")
    if k:
        return int(k)
    try:
        if info.get("bytes") and info.get("duration"):
            return int(float(info["bytes"]) * 8 / float(info["duration"]) / 1000.0)
    except Exception:
        pass
    return None


def _tls_ctx(url):
    if str(url).lower().startswith("https") and CFG.get("insecure_tls"):
        c = ssl.create_default_context()
        c.check_hostname = False
        c.verify_mode = ssl.CERT_NONE
        return c
    return None


def verify_remote(url, headers=None, timeout=4.0, ctx=None, tries=1, err_out=None):
    """Ambil header lewat Range, baca strukturnya. Ini verifikasi objektif."""
    try:
        h = {"Range": "bytes=0-16383", "User-Agent": UA}
        h.update(headers or {})
        req = urllib.request.Request(url, headers=h)
        with urllib.request.urlopen(req, timeout=timeout, context=ctx or _tls_ctx(url)) as r:
            data = r.read(16384)
            ct = (r.headers.get("Content-Type") or "").lower()
            if ct.startswith("text/") or "html" in ct or "json" in ct or "xml" in ct:
                return None
            total = None
            cr = r.headers.get("Content-Range")
            if cr and "/" in cr:
                try:
                    total = int(cr.split("/")[-1].strip())
                except ValueError:
                    total = None
            info = probe_bytes(data, total)
            if info is None:
                return None
            info["verified"] = True
            info["magic"] = data[:4].decode("latin-1")
            return info
    except urllib.error.HTTPError as e:
        if err_out is not None:
            err_out["code"] = e.code
        if e.code in (429, 500, 502, 503) and int(tries) < 2:
            time.sleep(1.5)
            return verify_remote(url, headers=headers, timeout=timeout, ctx=ctx,
                                 tries=int(tries) + 1, err_out=err_out)
        log("verify gagal (HTTP %d)" % e.code, str(url)[:120])
        return None
    except Exception as e:
        log("verify gagal", str(url)[:120], repr(e))
        return None


def http_json(url, headers=None, timeout=8.0, method="GET", data=None):
    # UA eksplisit wajib: beberapa API di balik Cloudflare menolak UA bawaan Python
    # dengan HTTP 403 (error code 1010).
    h = {"User-Agent": UA, "Accept": "application/json"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h, method=method, data=data)
    with urllib.request.urlopen(req, timeout=timeout, context=_tls_ctx(url)) as r:
        body = r.read()
    return json.loads(body.decode("utf-8", "replace"))


def pick_rend(rends, want):
    """Rendisi terbaik pada atau di bawah kelas yang diminta."""
    if not rends:
        return None
    under = [r for r in rends if rank(r.get("class")) <= want]
    if under:
        return max(under, key=lambda r: rank(r.get("class")))
    return min(rends, key=lambda r: rank(r.get("class")))


def norm_txt(s):
    s = (s or "").lower()
    s = re.sub(r"[^0-9a-z\u00c0-\u024f ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def score_match(q, item):
    toks = norm_txt(q).split()
    hay = norm_txt(" ".join([item.get("title", ""), item.get("artist", ""), item.get("album", "")]))
    if not toks:
        return 0.0
    hit = sum(1 for t in toks if t in hay)
    return hit / float(len(toks))


def _b64(s):
    return base64.urlsafe_b64encode(s.encode("utf-8")).decode("ascii").rstrip("=")


def _ub64(s):
    s = s + "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s.encode("ascii")).decode("utf-8")


# --------------------------------------------------------------------------- HTTP

DEFAULTS = {
    "port": 8080,
    # Bind default 127.0.0.1 (hanya komputer ini). Untuk dipakai HP di jaringan
    # rumah, ubah jadi "0.0.0.0" di config.json - itu keputusan sadar pengguna.
    "host": "127.0.0.1",
    "public_base": "",
    "token": "",
    "allow_query_token": True,
    "trust_forwarded_host": False,
    "ticket_minutes": 15,
    "cache_max": 300,
    "cache_ttl_minutes": 30,
    "max_tracks": 25,
    "config": "config.json",
    "http_timeout": 12,
    "insecure_tls": False,
    "lossless_first": True,
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "nv-addon"
    sys_version = ""

    def log_message(self, fmt, *args):
        log("http", self.address_string(), fmt % args)

    def base(self):
        """Base URL untuk URL yang dikirim ke NovarioN.

        Host dari header TIDAK dipercaya mentah: hanya bentuk host/IP + port
        yang sah dipakai. X-Forwarded-Host hanya bila trust_forwarded_host=true
        (atau public_base diisi).
        """
        pb = (CFG.get("public_base") or "").strip()
        if pb:
            return pb.rstrip("/")
        cand = ""
        if CFG.get("trust_forwarded_host"):
            cand = (self.headers.get("X-Forwarded-Host") or "").split(",")[0]
        if not cand:
            cand = self.headers.get("Host") or ""
        cand = cand.strip()
        if not HOST_RE.match(cand):
            cand = "127.0.0.1:%d" % int(CFG.get("port", 8080))
        scheme = "https" if (self.headers.get("X-Forwarded-Proto") or "").strip().lower() == "https" else "http"
        return "%s://%s" % (scheme, cand.rstrip("/"))

    # --------------------------------------------------------- token & tiket
    SENS_PREFIX = ("/stream/", "/file/", "/dav/", "/raw/", "/debug/")
    SENS_EXACT = ("/search", "/health", "/stats", "/rescan", "/reindex", "/selftest",
                  "/cache", "/qz-selftest", "/qz-verify", "/qz-signcheck",
                  "/ov-selftest", "/au-selftest")

    def _hdr_token(self):
        """Token dari header (cara utama): X-Addon-Token atau Authorization: Bearer."""
        t = (self.headers.get("X-Addon-Token") or "").strip()
        if t:
            return t
        a = (self.headers.get("Authorization") or "").strip()
        if a.lower().startswith("bearer "):
            return a[7:].strip()
        return ""

    def need_token(self, path):
        """Rute yang menuntut token bila CFG['token'] diisi."""
        if path.startswith(self.SENS_PREFIX):
            return True
        return (path.rstrip("/") or "/") in self.SENS_EXACT

    def tok_ok(self, query=None, allow_ticket=False, tid=None):
        """True bila token belum diisi, atau cocok (perbandingan waktu tetap).

        Header diutamakan; parameter query hanya untuk kompatibilitas NovarioN
        (protokol addon hanya bisa menambah parameter query) dan bisa dimatikan
        lewat allow_query_token=false. Tiket singkat dipakai untuk URL berkas.
        """
        want = (CFG.get("token") or "").strip()
        if not want:
            return True
        got = self._hdr_token()
        if not got and CFG.get("allow_query_token", True):
            got = ((query or {}).get("token") or "").strip()
        if got and hmac.compare_digest(got, want):
            return True
        if allow_ticket and tid and _ticket_ok(want, tid, (query or {}).get("k")):
            return True
        return False

    def _file_id_from_path(self, path):
        """Id pada URL berkas (/file/, /dav/, /raw/) untuk validasi tiket."""
        for pre in ("/file/", "/dav/", "/raw/"):
            if path.startswith(pre):
                return urllib.parse.unquote(path[len(pre):])
        return None


    def send_json(self, obj, code=200, extra=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def err(self, code, msg):
        self.send_json({"error": msg, "addon": NAME}, code)

    def do_HEAD(self):
        self.route(head=True)

    def do_GET(self):
        self.route(head=False)

    def route(self, head=False):
        u = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(u.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(u.query, keep_blank_values=True).items()}
        t0 = time.time()
        # Rute sensitif menuntut token bila CFG["token"] diisi (header diutamakan).
        # URL berkas boleh memakai tiket singkat (token tetap tidak pernah ke URL).
        if self.need_token(path):
            fid = self._file_id_from_path(path)
            if not self.tok_ok(query, allow_ticket=bool(fid), tid=fid):
                return self.err(401, "token/tiket salah atau belum diisi")
        try:
            if path in ("/", "/index.html"):
                self.send_json({"addon": NAME, "manifest": "/manifest.json",
                                "routes": ["/manifest.json", "/search", "/stream/{id}", "/health", "/stats"]})
            elif path == "/manifest.json":
                self.send_json(manifest())
            elif path == "/health":
                self.send_json({"ok": True, "addon": NAME, "config": CFG.get("config_path"),
                                "state": STATE, "errors": LAST_ERR[-6:],
                                "uptime_s": int(time.time() - T0)})
            elif path == "/stats":
                st = {"addon": NAME, "config": CFG.get("config_path")}
                st.update(prov_stats() or {})
                self.send_json(st)
            elif path == "/search":
                q = (query.get("q") or query.get("title") or "").strip()
                quality = query.get("quality") or "master"
                if quality not in CLS:
                    quality = "master"
                if not q:
                    return self.send_json({"tracks": [], "note": "q kosong"})
                want = rank(quality)
                tracks = prov_search(q, quality, want, query, self.base()) or []
                tracks = sorted(tracks, key=lambda t: -t.get("_score", 0))[:int(CFG.get("max_tracks", 25))]
                for t in tracks:
                    t.pop("_score", None)
                log("search", q, quality, len(tracks), "%.0fms" % ((time.time() - t0) * 1000))
                self.send_json({"tracks": tracks, "addon": NAME, "quality": quality,
                                "ms": int((time.time() - t0) * 1000)})
            elif path.startswith("/stream/"):
                tid = path[len("/stream/"):]
                quality = query.get("quality") or "master"
                if quality not in CLS:
                    quality = "master"
                want = rank(quality)
                out = prov_stream(tid, quality, want, query, self.base())
                if not out or not out.get("url"):
                    log("stream miss", tid, quality)
                    return self.err(404, "stream tidak tersedia untuk id ini")
                out.setdefault("addon", NAME)
                log("stream", tid, quality, out.get("codec"), "%.0fms" % ((time.time() - t0) * 1000))
                self.send_json(out)
            elif prov_routes(self, path, query, head):
                return
            else:
                self.err(404, "rute tidak dikenal")
        except BrokenPipeError:
            pass
        except Exception as e:
            note_err("route %s: %r" % (path, e))
            try:
                self.err(500, "kesalahan internal addon; detail ada di log server")
            except Exception:
                pass

    def serve_range(self, path, info=None, download_name=None):
        """Sajikan berkas lokal dengan Range. NovarioN memakai Range 0-4095."""
        try:
            size = os.path.getsize(path)
        except OSError:
            return self.err(404, "berkas hilang")
        start, end = 0, size - 1
        rng = self.headers.get("Range") or ""
        partial = False
        if rng.startswith("bytes="):
            spec = rng[6:].split(",")[0].strip()
            a, _, b2 = spec.partition("-")
            try:
                if a == "":
                    start = max(0, size - int(b2))
                else:
                    start = int(a)
                    end = int(b2) if b2 else size - 1
                end = min(end, size - 1)
                partial = True
            except ValueError:
                start, end, partial = 0, size - 1, False
        if start > end or start >= size:
            self.send_response(416)
            self.send_header("Content-Range", "bytes */%d" % size)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", mime_of(info))
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if partial:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        if download_name:
            self.send_header("Content-Disposition", _cd_value(download_name))
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(262144, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def relay_remote(self, url, headers=None, info=None, timeout=30, ctx=None):
        """Teruskan permintaan Range ke sumber jauh."""
        try:
            h = {"User-Agent": UA}
            h.update(headers or {})
            if self.headers.get("Range"):
                h["Range"] = self.headers["Range"]
            req = urllib.request.Request(url, headers=h)
            with urllib.request.urlopen(req, timeout=timeout, context=ctx or _tls_ctx(url)) as r:
                code = r.status
                if code not in (200, 206):
                    return self.err(502, "sumber jauh menolak (%d)" % code)
                self.send_response(code)
                self.send_header("Content-Type", r.headers.get("Content-Type") or mime_of(info))
                self.send_header("Accept-Ranges", "bytes")
                for k in ("Content-Length", "Content-Range", "Content-Disposition"):
                    v = r.headers.get(k)
                    if v:
                        self.send_header(k, v)
                self.end_headers()
                if self.command == "HEAD":
                    return
                while True:
                    chunk = r.read(262144)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except Exception as e:
            log("relay gagal", str(url)[:120], repr(e))
            try:
                self.err(502, "relay gagal; detail ada di log server")
            except Exception:
                pass


# --------------------------------------------------------------------------- manifest

MANIFEST = {}


def manifest():
    m = dict(MANIFEST)
    st = prov_stats() or {}
    if st.get("configured") is False:
        m["name"] = "%s (belum dikonfigurasi)" % m.get("name", NAME)
        m["note"] = st.get("hint", "")
    return m


def load_manifest():
    global MANIFEST
    p = os.path.join(_base_dir(), "manifest.json")
    try:
        MANIFEST = json.load(open(p, encoding="utf-8"))
    except Exception as e:
        note_err("manifest.json tidak terbaca: %r" % e)
        MANIFEST = {"id": "nv.novarion.addon", "name": NAME, "version": "1.0.0",
                    "resources": ["search", "stream"]}


DEFAULTS.update({
    "port": 8788,
    "ia_collection": ["netlabels", "etree", "audio_music"],
    "ia_rows": 25,
    "ia_docs": 12,
    "ia_meta_max": 8,
    "ia_workers": 8,
    "ia_verify": 2,
    "ia_verify_timeout": 5.0,
    "ia_cache_minutes": 10,
})

_IA_CACHE = {}
_IA_META = {}
_IA_LOCK = threading.Lock()

IA_AUDIO_FMT = ("flac", "24bit flac", "wave", "aiff", "shorten", "dsd", "dff", "mp3",
                "vbr mp3", "ogg vorbis", "ogg", "opus", "aac", "alac", "mp4", "sample")
IA_AUDIO_EXT = (".flac", ".wav", ".wave", ".aif", ".aiff", ".aifc", ".dsf", ".dff",
                ".mp3", ".ogg", ".oga", ".opus", ".m4a", ".mp4", ".shn")


def _kbps(size, length):
    try:
        size = float(size)
        length = float(length)
    except (TypeError, ValueError):
        return None
    if size <= 0 or length <= 0:
        return None
    return int(size * 8 / length / 1000.0)


def _secs(length):
    if length is None:
        return None
    s = str(length).strip()
    if not s:
        return None
    try:
        if ":" in s:
            total = 0
            for part in s.split(":"):
                total = total * 60 + float(part or 0)
            return round(total, 2)
        v = float(s)
        return round(v, 2) if v > 0 else None
    except ValueError:
        return None


def _ia_fmt_label(fmt, name, size, length):
    low = ("%s %s" % (fmt or "", name or "")).lower()
    if "dsd" in low or low.strip().endswith((".dsf", ".dff")):
        return "DSD"
    if "flac" in low:
        return "FLAC 24-bit" if ("24" in low and "bit" in low) else "FLAC"
    if low.strip().endswith((".wav", ".wave")) or "wave" in low:
        return "WAV"
    if low.strip().endswith((".aif", ".aiff", ".aifc")) or "aiff" in low:
        return "AIFF"
    if "shorten" in low or low.strip().endswith(".shn"):
        return "Shorten"
    if "opus" in low:
        return "Opus"
    if "vorbis" in low or "ogg" in low:
        return "Ogg Vorbis"
    if "alac" in low:
        return "ALAC"
    if low.strip().endswith((".m4a", ".mp4")) or "aac" in low:
        return "AAC"
    k = _kbps(size, length)
    if k:
        return "MP3 %d kbps" % k
    return "MP3"


def _ia_class(label, name, size, length):
    low = ("%s %s" % (label or "", name or "")).lower()
    if "dsd" in low or low.strip().endswith((".dsf", ".dff")):
        return "master"
    if "flac" in low:
        return "hires" if "24-bit" in label else "lossless"
    if label in ("WAV", "AIFF", "Shorten"):
        return "lossless"
    if label == "ALAC":
        return "lossless"
    k = _kbps(size, length)
    if label.startswith("MP3") and k and k < 160:
        return "low"
    if label in ("Opus", "Ogg Vorbis", "AAC") and k and k < 160:
        return "low"
    return "high"


_IA_LOSSLESS_EXT = (".flac", ".wav", ".aiff", ".aif", ".alac", ".dsf", ".dff")


def _ia_restricted(md):
    """Item yang dikunci (program peminjaman Internet Archive) tidak bisa diunduh."""
    meta = (md or {}).get("metadata") or {}
    if str(meta.get("access-restricted-item") or "").lower() in ("1", "true", "yes"):
        return True
    coll = meta.get("collection") or []
    if isinstance(coll, str):
        coll = [coll]
    return any(str(c).lower() in ("inlibrary", "printdisabled") for c in coll)


def _ia_claim(rend):
    """Kelas untuk aplikasi. Tanpa verifikasi, klaim lossless hanya dari bukti wadah."""
    if rend.get("verified"):
        return rend["class"]
    u = str(rend.get("url") or "").lower().split("?")[0]
    lab = str(rend.get("label") or "").lower()
    if u.endswith(_IA_LOSSLESS_EXT) or "flac" in lab or "pcm" in lab or "wav" in lab:
        return "lossless" if rank(rend.get("class")) >= rank("lossless") else rend.get("class")
    return "unknown"


def _ia_rends(md):
    """Semua rendition audio layak dari metadata item -> list kandidat."""
    out = []
    for f in (md.get("files") or []):
        name = f.get("name") or ""
        if not name:
            continue
        fmt = (f.get("format") or "").strip()
        low = name.lower()
        is_audio = low.endswith(IA_AUDIO_EXT) or ("dsd" in fmt.lower()) or (fmt.lower() in IA_AUDIO_FMT)
        if not is_audio:
            continue
        label = _ia_fmt_label(fmt, name, f.get("size"), f.get("length"))
        cls = _ia_class(label, name, f.get("size"), f.get("length"))
        out.append({
            "name": name,
            "url": "https://archive.org/download/%s/%s" % (urllib.parse.quote(md.get("_id") or ""),
                                                           urllib.parse.quote(name)),
            "label": label,
            "class": cls,
            "kbps": _kbps(f.get("size"), f.get("length")),
            "size": f.get("size"),
            "duration": _secs(f.get("length")),
            "verified": False,
        })
    out.sort(key=lambda r: -rank(r["class"]))
    return out


def _ia_docs(q):
    rows = int(CFG.get("ia_rows", 40))
    cols = CFG.get("ia_collection") or ["netlabels", "etree", "audio_music"]
    coll = " OR ".join("collection:%s" % c for c in cols)
    query = "(%s) AND mediatype:audio AND (%s)" % (q, coll)
    fl = ["identifier", "title", "creator", "year", "date", "licenseurl"]
    params = "&".join("fl" + urllib.parse.quote("[]") + "=" + f for f in fl)
    url = ("https://archive.org/advancedsearch.php?q=" + urllib.parse.quote(query)
           + "&" + params + "&rows=" + str(rows) + "&page=1&output=json")
    js = http_json(url, timeout=float(CFG.get("http_timeout", 12)))
    docs = ((js or {}).get("response") or {}).get("docs") or []
    out = []
    for d in docs:
        ident = d.get("identifier")
        if not ident:
            continue
        title = d.get("title") or ident
        if isinstance(title, list):
            title = title[0] if title else ident
        creator = d.get("creator")
        if isinstance(creator, list):
            creator = ", ".join(str(c) for c in creator[:2])
        out.append({"id": ident, "title": str(title), "artist": str(creator or ""),
                    "license": d.get("licenseurl") or "", "year": d.get("year") or "",
                    "date": d.get("date") or ""})
    for it in out:
        it["_score"] = score_match(q, it)
        it["_rank_score"] = it["_score"]
    return out


def _ia_meta(ident):
    with _IA_LOCK:
        hit = _IA_CACHE.get(ident)
    if hit and (time.time() - hit[0]) < float(CFG.get("ia_cache_minutes", 10)) * 60:
        return hit[1]
    try:
        js = http_json("https://archive.org/metadata/" + urllib.parse.quote(ident),
                       timeout=float(CFG.get("http_timeout", 12)))
    except Exception as e:
        note_err("metadata gagal %s: %r" % (ident, e))
        return None
    if isinstance(js, dict):
        js["_id"] = ident
    with _IA_LOCK:
        _IA_META[ident] = js
    _cache_put(_IA_CACHE, _IA_LOCK, ident, js,
               ttl=float(CFG.get("ia_cache_minutes", 10)) * 60)
    return js


def _ia_verify(rend):
    if not rend:
        return rend
    key = ("v", rend["url"])
    with _IA_LOCK:
        hit = _IA_CACHE.get(key)
    if hit and (time.time() - hit[0]) < float(CFG.get("ia_cache_minutes", 10)) * 60:
        info = hit[1]
    else:
        err = {}
        info = verify_remote(rend["url"], timeout=float(CFG.get("ia_verify_timeout", 6.0)),
                             err_out=err)
        if err.get("code"):
            rend["stream_error"] = int(err["code"])
        _cache_put(_IA_CACHE, _IA_LOCK, key, info,
                   ttl=float(CFG.get("ia_cache_minutes", 10)) * 60)
    if info:
        rend["class"] = classify(info, kbps_of(info) or rend.get("kbps"))
        rend["verified"] = True
        rend["label"] = fmt_of(info, rend["label"], rend.get("kbps"))
        if info.get("duration"):
            rend["duration"] = info["duration"]
        for k in ("bits", "rate", "magic", "container", "codec"):
            if info.get(k) is not None:
                rend[k] = info[k]
    return rend


def prov_init():
    log("archive: koleksi", CFG.get("ia_collection"), "| rows", CFG.get("ia_rows"))


def prov_stats():
    with _IA_LOCK:
        c = len(_IA_CACHE)
    return {"configured": True, "cache_entries": c,
            "collections": CFG.get("ia_collection"),
            "rows": CFG.get("ia_rows"), "verify_per_request": CFG.get("ia_verify")}


def prov_search(q, quality, want, query, base):
    docs = _ia_docs(q)
    docs = [d for d in docs if d["_score"] > 0] or docs
    docs.sort(key=lambda d: -d["_score"])
    docs = docs[:int(CFG.get("ia_docs", 18))]
    meta_docs = docs[:int(CFG.get("ia_meta_max", 12))]
    metas = []
    workers = max(1, min(12, int(CFG.get("ia_workers", 6))))
    with _cf.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_ia_meta, d["id"]): d for d in meta_docs}
        for fu in _cf.as_completed(futs):
            try:
                m = fu.result()
            except Exception as e:
                note_err("metadata: %r" % e)
                m = None
            if m:
                metas.append((futs[fu], m))
    rows = []
    for d, md in metas:
        meta = md.get("metadata") or {}
        rends = _ia_rends(md)
        if not rends:
            continue
        title = meta.get("title") or d["title"]
        if isinstance(title, list):
            title = title[0] if title else d["title"]
        artist = meta.get("creator") or d["artist"]
        if isinstance(artist, list):
            artist = ", ".join(str(a) for a in artist[:2])
        rows.append({
            "doc": d, "md": md, "rends": rends,
            "title": str(title), "artist": str(artist or ""),
            "album": str(meta.get("album") or meta.get("collection") or ""),
            "license": md.get("metadata", {}).get("licenseurl") or d.get("license") or "",
            "score": d["_score"],
        })
    # verifikasi header untuk kandidat terbaik (paralel, dibatasi anggaran)
    budget = int(CFG.get("ia_verify", 3))
    picks = []
    for r in rows:
        if _ia_restricted(r["md"]):
            continue
        want_pick = pick_rend(r["rends"], want)
        if want_pick:
            picks.append((r, want_pick))
    picks = [(r, rd) for (r, rd) in picks if rd.get("stream_error") not in (401, 403, 404, 451)]
    picks.sort(key=lambda pr: (-rank(pr[1]["class"]), -pr[0]["score"]))
    jobs = [pr for pr in picks if not pr[1].get("verified")][:budget]
    if jobs:
        with _cf.ThreadPoolExecutor(max_workers=max(1, min(6, len(jobs)))) as ex:
            list(ex.map(lambda pr: _ia_verify(pr[1]), jobs))
    out = []
    for r, rend in picks:
        t = {
            "id": r["doc"]["id"],
            "title": r["title"],
            "artist": r["artist"],
            "album": r["album"],
            "format": rend["label"],
            "duration": rend.get("duration") if rend.get("duration") is not None else -1,
            "atmos": False,
            "streamURL": rend["url"],
            "class": _ia_claim(rend),
            "verified": bool(rend.get("verified")),
            "source": "Internet Archive",
            "license": r.get("license"),
            "collection": (r["md"].get("metadata") or {}).get("collection") or "",
            "_score": r["score"],
        }
        for k in ("bits", "rate", "kbps", "magic", "container", "codec"):
            if rend.get(k) is not None:
                t[k] = rend[k]
        if not t["verified"]:
            t["klaim"] = "kelas dari metadata Internet Archive, belum diverifikasi"
        out.append(t)
    out.sort(key=lambda t: (-t["_score"], -rank(t["class"])))
    log("archive: %d hasil dari %d dokumen (%d metadata)" % (len(out), len(docs), len(metas)))
    return out[:int(CFG.get("max_tracks", 25))]


def prov_stream(tid, quality, want, query, base):
    md = _ia_meta(tid)
    if not md:
        return None
    rends = _ia_rends(md)
    # cari dulu di cache verifikasi
    for r in rends:
        with _IA_LOCK:
            hit = _IA_CACHE.get(("v", r["url"]))
        if hit and hit[1]:
            r["class"] = classify(hit[1], kbps_of(hit[1]) or r.get("kbps"))
            r["verified"] = True
            r["label"] = fmt_of(hit[1], r["label"], r.get("kbps"))
    rend = pick_rend(rends, want)
    if not rend:
        return None
    if not rend.get("verified"):
        _ia_verify(rend)
    return {"url": rend["url"], "streamURL": rend["url"], "format": rend["label"],
            "container": rend.get("container"), "codec": rend.get("codec"),
            "duration": rend.get("duration") if rend.get("duration") is not None else -1,
            "class": rend["class"], "verified": bool(rend.get("verified")),
            "source": "Internet Archive", "bits": rend.get("bits"), "rate": rend.get("rate"),
            "kbps": rend.get("kbps"), "magic": rend.get("magic")}


def prov_routes(h, path, query, head):
    if path == "/selftest":
        info = verify_remote("https://archive.org/download/testmp3testfile/mpthreetest.mp3",
                             timeout=8.0)
        h.send_json({"addon": NAME, "archive_reachable": bool(info),
                     "probe": {"container": (info or {}).get("container"),
                               "magic": (info or {}).get("magic"),
                               "kbps": (info or {}).get("kbps"),
                               "class": classify(info, kbps_of(info))}})
        return True
    if path == "/cache":
        with _IA_LOCK:
            h.send_json({"addon": NAME, "cache_entries": len(_IA_CACHE)})
        return True
    return False

T0 = time.time()


def _lan_ips():
    import socket as _s
    out = []
    try:
        for info in _s.getaddrinfo(_s.gethostname(), None, _s.AF_INET):
            ip = info[4][0]
            if ip not in out and not ip.startswith("127."):
                out.append(ip)
    except Exception:
        pass
    if not out:
        out = ["127.0.0.1"]
    return out[:3]


def _parse_args():
    ap = argparse.ArgumentParser(description="Server addon NovarioN: " + NAME)
    ap.add_argument("--port", type=int, help="port HTTP (default dari config.json)")
    ap.add_argument("--host", help="alamat bind (default 127.0.0.1; pakai 0.0.0.0 untuk jaringan rumah)")
    ap.add_argument("--config", help="lokasi config.json")
    ap.add_argument("--dir", help="folder kerja addon")
    a, _ = ap.parse_known_args()
    return a


def main():
    a = _parse_args()
    if getattr(a, "dir", None):
        os.environ["NVADDON_DIR"] = a.dir
    load_cfg(getattr(a, "config", None))
    if getattr(a, "port", None):
        CFG["port"] = int(a.port)
    if getattr(a, "host", None):
        CFG["host"] = a.host
    load_manifest()
    prov_init()
    host = CFG.get("host", "127.0.0.1")
    port = int(CFG.get("port", 8080))
    log("mulai", "%s:%d" % (host, port), "| config:", CFG.get("config_path"))
    if str(host) in ("127.0.0.1", "localhost"):
        log('catatan: bind lokal. Untuk dipakai dari HP, set "host": "0.0.0.0" di config.json')
    if not (CFG.get("token") or "").strip():
        log("catatan: token kosong - siapa pun di jaringan yang sama bisa memakai addon ini")
    log("tempel di NovarioN (Pengaturan > Sumber):")
    for ip in _lan_ips():
        log("   http://%s:%d/manifest.json" % (ip, port))
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("berhenti")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
