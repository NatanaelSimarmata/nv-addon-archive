#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Selftest addon NovarioN (v1.1.0).

Dipakai setelah server jalan:
    python3 selftest.py                 # kata kunci default
    python3 selftest.py beethoven
    python3 selftest.py beethoven --base http://127.0.0.1:8788
    python3 selftest.py beethoven --port 8788
    python3 selftest.py --token RAHASIA   # paksa token tertentu

Diperiksa:
  * /manifest.json (id wajib), /health, /search, /stream/{id}, /stats
  * header berkas: status Range + 12 byte pertama, seperti yang divalidasi NovarioN
  * keamanan: rute sensitif menjawab 401 tanpa token, dan URL stream TIDAK
    memuat token tetap (hanya tiket sementara)
  * tanda tangan Qobuz (bila server.py setempat menyediakannya)
"""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
UA = "nv-addon-selftest/1.1"
MAGIC = ("fLaC", "RIFF", "FORM", "DSD ", "FRM8", "ftyp")


def _cfg():
    for name in ("config.json", "config.example.json"):
        try:
            with open(os.path.join(HERE, name), encoding="utf-8") as f:
                return json.load(f) or {}
        except Exception:
            continue
    return {}


CFG = _cfg()
TOKEN = (CFG.get("token") or "").strip()


def _port_from_config():
    return int(CFG.get("port") or 8080)


def get(url, headers=None, timeout=25, with_token=True):
    """UA selalu ikut (Cloudflare menolak UA bawaan Python dengan 403)."""
    h = {"User-Agent": UA}
    h.update(headers or {})
    if with_token and TOKEN:
        h["X-Addon-Token"] = TOKEN
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, dict(r.headers), r.read()


def check_signature(msgs, fails):
    """Verifikasi tanda tangan Qobuz (hanya ada di addon Qobuz)."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    try:
        import server as S
        fn = getattr(S, "qz_sign_vectors", None)
    except Exception as e:
        print("[catatan] server.py tidak bisa di-import untuk uji tanda tangan: %r" % e)
        return
    if not fn:
        return
    print("--- tanda tangan Qobuz ---")
    rows = fn()
    for r in rows:
        print("  [%s] %s ts=%s got=%s" % ("OK" if r["ok"] else "GAGAL", r["path"], r["ts"], r["got"]))
        if not r["ok"]:
            fails.append("vektor tanda tangan %s ts=%s tidak cocok" % (r["path"], r["ts"]))
    print("  vektor: %s" % ("cocok dengan acuan (dihitung Node.js)" if all(r["ok"] for r in rows)
                            else "TIDAK cocok dengan acuan"))
    if not any(r["ok"] for r in rows):
        return
    try:
        _st, _h, body = get(base_of_selftest() + "/qz-signcheck")
        js = json.loads(body.decode("utf-8", "replace"))
        print("  /qz-signcheck vector_ok=%s login=%s live=%s" % (
            js.get("vector_ok"), json.dumps(js.get("login"), ensure_ascii=False),
            json.dumps(js.get("live_sign_test"), ensure_ascii=False)))
        if js.get("live_note"):
            print("  catatan: %s" % js["live_note"])
            print("  -> TIDAK TERVERIFIKASI penuh tanpa app_secret nyata (uji ke server Qobuz belum dilakukan)")
    except Exception as e:
        print("  [catatan] /qz-signcheck: %r" % (e if isinstance(e, str) else repr(e)))


BASE = ""


def base_of_selftest():
    return BASE


def main(argv):
    global BASE, TOKEN
    kw = None
    base = None
    port = None
    forced_token = None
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
        if a == "--token" and i + 1 < len(argv):
            forced_token = argv[i + 1]
            i += 2
            continue
        if a in ("-h", "--help"):
            print(__doc__)
            return 0
        if kw is None:
            kw = a
        i += 1
    if forced_token is not None:
        TOKEN = forced_token
    port = port or _port_from_config()
    BASE = (base or "http://127.0.0.1:%d" % port).rstrip("/")
    kw = kw or "master"
    fails = []

    print("== addon selftest v1.1.0 ==")
    print("base        : %s" % BASE)
    print("kata kunci  : %s" % kw)
    print("token       : %s" % ("diisi (dipakai header X-Addon-Token)" if TOKEN else "kosong"))

    # --- keamanan: rute sensitif tanpa token harus 401 bila token diisi -------
    if TOKEN:
        for p in ("/stats", "/health", "/search?q=" + urllib.parse.quote(kw)):
            try:
                _st, _h, _ = get(BASE + p, with_token=False, timeout=10)
                print("[GAGAL] %s tanpa token menjawab 200 (seharusnya 401)" % p)
                fails.append("%s tidak menuntut token" % p)
            except urllib.error.HTTPError as e:
                print("[%s] %s tanpa token -> HTTP %s" % ("OK" if e.code == 401 else "CATATAN",
                                                          p, e.code))
                if e.code != 401:
                    fails.append("%s tanpa token menjawab %s, bukan 401" % (p, e.code))
            except Exception as e:
                print("[catatan] uji token %s: %r" % (p, e))
    else:
        print("[catatan] token kosong di config: rute sensitif terbuka untuk LAN. Uji 401 dilewati.")

    try:
        _st, _h, body = get(BASE + "/manifest.json")
        man = json.loads(body.decode("utf-8", "replace"))
        ok = bool(man.get("id"))
        print("[%s] /manifest.json  id=%s  name=%s  v=%s" % ("OK" if ok else "GAGAL",
                                                             man.get("id"), man.get("name"),
                                                             man.get("version")))
        if not ok:
            fails.append("manifest tanpa id (NovarioN akan menolak addon ini)")
    except Exception as e:
        print("[GAGAL] /manifest.json: %r" % e)
        fails.append("manifest tidak terbaca")

    try:
        _st, _h, body = get(BASE + "/health")
        h = json.loads(body.decode("utf-8", "replace"))
        print("[OK] /health  errors=%s" % (h.get("errors") or []))
    except Exception as e:
        print("[catatan] /health: %r" % e)

    tracks = []
    q = urllib.parse.urlencode({"q": kw, "quality": "master"})
    try:
        _st, _h, body = get(BASE + "/search?" + q)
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
            _st, _h, body = get(BASE + "/stream/" + urllib.parse.quote(str(tid)) + "?quality=master")
            sj = json.loads(body.decode("utf-8", "replace"))
            url = sj.get("url") or sj.get("streamURL") or sj.get("streamUrl")
            print("  stream %s -> %s  class=%s verified=%s" % (tid, (url or "")[:70],
                                                               sj.get("class"), sj.get("verified")))
            if not url:
                fails.append("stream %s tanpa url" % tid)
                continue
            if TOKEN and urllib.parse.quote(TOKEN) in url:
                print("    [GAGAL] URL stream memuat token tetap (kebocoran token)")
                fails.append("stream %s membocorkan token di URL" % tid)
            if url.startswith("/"):
                url = BASE + url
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
        _st, _h, body = get(BASE + "/stats")
        s = json.loads(body.decode("utf-8", "replace"))
        s.pop("addon", None)
        s.pop("config", None)
        print("[OK] /stats  %s" % json.dumps(s, ensure_ascii=False)[:240])
    except Exception as e:
        print("[catatan] /stats: %r" % e)

    check_signature(None, fails)

    print("== hasil: %s ==" % ("LULUS" if not fails else "ADA MASALAH"))
    for f in fails:
        print(" - %s" % f)
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
