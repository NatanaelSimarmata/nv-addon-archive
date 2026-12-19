#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Selftest addon NovarioN.

Dipakai setelah server jalan:
    python3 selftest.py                 # kata kunci default
    python3 selftest.py beethoven
    python3 selftest.py beethoven --base http://127.0.0.1:8788
    python3 selftest.py beethoven --port 8788

Diperiksa: /manifest.json, /health, /search, /stream/{id}, lalu header berkas
(12 byte pertama + status Range) persis seperti yang divalidasi NovarioN.
"""

import json
import os
import sys
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
UA = "nv-addon-selftest/1.0"
MAGIC = ("fLaC", "RIFF", "FORM", "DSD ", "FRM8", "ftyp")


def _port_from_config():
    for name in ("config.json", "config.example.json"):
        try:
            with open(os.path.join(HERE, name), encoding="utf-8") as f:
                return int((json.load(f) or {}).get("port") or 8080)
        except Exception:
            continue
    return 8080


def get(url, headers=None, timeout=25):
    # UA harus selalu ikut: beberapa CDN/Cloudflare menolak UA bawaan Python dengan 403.
    h = {"User-Agent": UA}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, dict(r.headers), r.read()


def main(argv):
    kw = None
    base = None
    port = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--base" and i + 1 < len(argv):
            base = argv[i + 1]
            i += 2
            continue
        if a == "--port" and i + 1 < len(argv):
            port = int(argv[i + 1])
            i += 2
            continue
        if a in ("-h", "--help"):
            print(__doc__)
            return 0
        if kw is None:
            kw = a
        i += 1
    port = port or _port_from_config()
    base = (base or "http://127.0.0.1:%d" % port).rstrip("/")
    kw = kw or "master"
    fails = []

    print("== addon selftest ==")
    print("base        : %s" % base)
    print("kata kunci  : %s" % kw)

    try:
        _st, _h, body = get(base + "/manifest.json")
        man = json.loads(body.decode("utf-8", "replace"))
        ok = bool(man.get("id"))
        print("[%s] /manifest.json  id=%s  name=%s" % ("OK" if ok else "GAGAL",
                                                       man.get("id"), man.get("name")))
        if not ok:
            fails.append("manifest tanpa id (NovarioN akan menolak addon ini)")
    except Exception as e:
        print("[GAGAL] /manifest.json: %r" % e)
        fails.append("manifest tidak terbaca")

    try:
        _st, _h, body = get(base + "/health")
        h = json.loads(body.decode("utf-8", "replace"))
        print("[OK] /health  errors=%s" % (h.get("errors") or []))
    except Exception as e:
        print("[catatan] /health: %r" % e)

    tracks = []
    q = urllib.parse.urlencode({"q": kw, "quality": "master"})
    try:
        _st, _h, body = get(base + "/search?" + q)
        js = json.loads(body.decode("utf-8", "replace"))
        tracks = js.get("tracks") or js.get("results") or []
        print("[%s] /search?%s  %d hasil (%s ms)" % ("OK" if tracks else "KOSONG", q,
                                                     len(tracks), js.get("ms")))
    except Exception as e:
        print("[GAGAL] /search: %r" % e)
        fails.append("search gagal")

    for t in tracks[:3]:
        tid = t.get("id")
        try:
            _st, _h, body = get(base + "/stream/" + urllib.parse.quote(str(tid)) + "?quality=master")
            sj = json.loads(body.decode("utf-8", "replace"))
            url = sj.get("url") or sj.get("streamURL") or sj.get("streamUrl")
            print("  stream %s -> %s  class=%s verified=%s" % (tid, (url or "")[:70],
                                                               sj.get("class"), sj.get("verified")))
            if not url:
                fails.append("stream %s tanpa url" % tid)
                continue
            if url.startswith("/"):
                url = base + url
            st2, h2, data = get(url, {"Range": "bytes=0-4095"})
            magic = data[:4].decode("latin-1")
            ct = h2.get("Content-Type") or ""
            cr = h2.get("Content-Range") or ""
            good_ct = not any(x in ct.lower() for x in ("text/", "html", "json", "xml"))
            print("    berkas: HTTP %s  CT=%s  CR=%s  magic=%r" % (st2, ct, cr, magic))
            if st2 not in (200, 206):
                fails.append("berkas %s menjawab HTTP %s" % (tid, st2))
            if not good_ct:
                fails.append("Content-Type %r ditolak NovarioN" % ct)
            if magic not in MAGIC:
                print("    catatan: magic %r bukan lossless; NovarioN hanya memakai berkas "
                      "lossless untuk tier tinggi" % magic)
        except Exception as e:
            print("  [GAGAL] stream %s: %r" % (tid, e))
            fails.append("stream %s gagal" % tid)

    try:
        _st, _h, body = get(base + "/stats")
        s = json.loads(body.decode("utf-8", "replace"))
        s.pop("addon", None)
        s.pop("config", None)
        print("[OK] /stats  %s" % json.dumps(s, ensure_ascii=False)[:240])
    except Exception as e:
        print("[catatan] /stats: %r" % e)

    print("== hasil: %s ==" % ("LULUS" if not fails else "ADA MASALAH"))
    for f in fails:
        print(" - %s" % f)
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
