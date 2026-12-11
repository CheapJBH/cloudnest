#!/usr/bin/env python3
# Cloudnest —— 完整网盘（用户/文件/分享/回收站/预览/搜索）
import os, sys, json, time, hmac, hashlib, base64, secrets, shutil, sqlite3, mimetypes
import urllib.parse, urllib.request, http.client
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from email.utils import parsedate_to_datetime

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("CLOUDNEST_ROOT") or os.path.join(BASE, "files")
DB = os.environ.get("CLOUDNEST_DB") or os.path.join(BASE, "data.db")
PORT = int(os.environ.get("CLOUDNEST_PORT", "5212"))
ADMIN_USER = os.environ.get("CLOUDNEST_ADMIN_USER", "admin")
ADMIN_PASS = os.environ.get("CLOUDNEST_ADMIN_PASSWORD", "")
TRASH_DIR = os.environ.get("CLOUDNEST_TRASH") or os.path.join(BASE, "trash")
SECRET_FILE = os.path.join(BASE, ".secret")
if os.path.exists(SECRET_FILE):
    SECRET = open(SECRET_FILE, "rb").read()
else:
    SECRET = os.urandom(32)
    open(SECRET_FILE, "wb").write(SECRET)

# ---------------- db ----------------
def db():
    c = sqlite3.connect(DB, timeout=15)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c

def init_db():
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(
      id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
      pwd TEXT NOT NULL, role TEXT DEFAULT 'user', created_at INTEGER);
    CREATE TABLE IF NOT EXISTS shares(
      id INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT UNIQUE NOT NULL,
      path TEXT NOT NULL, owner INTEGER NOT NULL, pwd TEXT DEFAULT '',
      expires_at INTEGER DEFAULT 0, created_at INTEGER, downloads INTEGER DEFAULT 0,
      max_downloads INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS trash(
      id INTEGER PRIMARY KEY AUTOINCREMENT, owner INTEGER NOT NULL,
      original_path TEXT NOT NULL, trash_name TEXT NOT NULL, deleted_at INTEGER);
    """)
    if not c.execute("SELECT 1 FROM users WHERE username=?", (ADMIN_USER,)).fetchone():
        pw = ADMIN_PASS
        if not pw:
            pw = secrets.token_urlsafe(12)
            with open(os.path.join(BASE, ".initial-admin-password"), "w") as f:
                f.write(pw + "\n")
            print("[cloudnest] created admin '%s', initial password: %s" % (ADMIN_USER, pw), flush=True)
        c.execute("INSERT INTO users(username,pwd,role,created_at) VALUES(?,?,?,?)",
                  (ADMIN_USER, hash_pwd(pw), "admin", int(time.time())))
    c.commit(); c.close()

def hash_pwd(p):
    return hashlib.pbkdf2_hmac("sha256", p.encode(), b"cloudnest-v1", 120000).hex()

def verify_pwd(p, h):
    return hmac.compare_digest(hash_pwd(p), h)

def sign(v):
    return hmac.new(SECRET, v.encode(), hashlib.sha256).hexdigest()

def make_token(uid):
    raw = "%d.%d" % (uid, int(time.time()))
    return raw + "." + sign(raw)

def parse_token(tok):
    try:
        uid, ts, sig = tok.split(".")
        if not hmac.compare_digest(sig, sign(uid + "." + ts)):
            return None
        if int(time.time()) - int(ts) > 86400 * 30:
            return None
        return int(uid)
    except Exception:
        return None

# ---------------- fs ----------------

def safe(path):
    p = os.path.realpath(os.path.join(ROOT, path.lstrip("/")))
    if p != ROOT and not p.startswith(ROOT + os.sep):
        raise ValueError("bad path")
    return p

def rel(p):
    r = os.path.relpath(p, ROOT)
    return "/" if r == "." else "/" + r

def entry(p, name):
    fp = os.path.join(p, name)
    try:
        st = os.stat(fp)
    except OSError:
        return None
    isdir = os.path.isdir(fp)
    return {"name": name, "dir": isdir, "size": 0 if isdir else st.st_size,
            "mtime": int(st.st_mtime), "path": rel(fp)}

def list_dir(path):
    p = safe(path)
    if not os.path.isdir(p):
        raise FileNotFoundError(path)
    out = []
    for name in os.listdir(p):
        if name.startswith(".cloudnest"):
            continue
        e = entry(p, name)
        if e:
            out.append(e)
    out.sort(key=lambda x: (not x["dir"], x["name"].lower()))
    return out

def human(n):
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return ("%d %s" % (n, u)) if u == "B" else ("%.1f %s" % (n, u))
        n /= 1024.0
    return "%.1f PB" % n

def disk_usage():
    st = os.statvfs(ROOT)
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    return {"total": total, "used": total - free, "free": free}

# ---------------- webdav (external disks) ----------------
def load_sources():
    raw = os.environ.get("CLOUDNEST_EXTRA") or ""
    cfg = os.path.join(BASE, "config.json")
    if not raw and os.path.exists(cfg):
        try:
            raw = open(cfg, encoding="utf-8").read()
        except OSError:
            raw = ""
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        print("[cloudnest] config.json / CLOUDNEST_EXTRA is not valid JSON, ignored", flush=True)
        data = {}
    return {k: v for k, v in data.items() if isinstance(v, dict) and v.get("url")}

SOURCES = load_sources()

def dav_req(src, method, path, headers=None):
    s = SOURCES[src]
    url = s["url"] + urllib.parse.quote(path.lstrip("/"))
    r = urllib.request.Request(url, method=method)
    r.add_header("Authorization", "Basic " + base64.b64encode(("%s:%s" % (s["user"], s["pass"])).encode()).decode())
    for k, v in (headers or {}).items():
        r.add_header(k, v)
    with urllib.request.urlopen(r, timeout=30) as resp:
        return resp.status, resp.read()

def dav_list(src, path):
    s = SOURCES[src]
    url = s["url"] + urllib.parse.quote(path.lstrip("/"))
    r = urllib.request.Request(url, method="PROPFIND")
    r.add_header("Authorization", "Basic " + base64.b64encode(("%s:%s" % (s["user"], s["pass"])).encode()).decode())
    r.add_header("Depth", "1")
    with urllib.request.urlopen(r, timeout=30) as resp:
        data = resp.read()
    base = urllib.parse.urlparse(url).path
    if not base.endswith("/"):
        base += "/"
    out = []
    for node in ET.fromstring(data).findall("d:response", {"d": "DAV:"}):
        href = node.findtext("d:href", default="", namespaces={"d": "DAV:"})
        href = urllib.parse.unquote(href)
        if href.startswith("http"):
            href = urllib.parse.urlparse(href).path
        if href == base or href == base.rstrip("/") or not href.startswith(base):
            continue
        nm = href[len(base):].strip("/")
        if not nm or "/" in nm:
            continue
        prop = node.find("d:propstat/d:prop", {"d": "DAV:"})
        isdir = prop is not None and prop.find("d:resourcetype/d:collection", {"d": "DAV:"}) is not None
        size = int(prop.findtext("d:getcontentlength", default="0", namespaces={"d": "DAV:"}) or 0) if prop is not None else 0
        lm = prop.findtext("d:getlastmodified", default="", namespaces={"d": "DAV:"}) if prop is not None else ""
        mtime = 0
        if lm:
            try: mtime = int(parsedate_to_datetime(lm).timestamp())
            except Exception: pass
        out.append({"name": nm, "dir": isdir, "size": size, "mtime": mtime, "path": (path.rstrip("/") + "/" + nm)})
    out.sort(key=lambda x: (not x["dir"], x["name"].lower()))
    return out

# ---------------- handlers ----------------
class H(BaseHTTPRequestHandler):
    server_version = "Cloudnest/1.0"
    def log_message(self, f, *a):
        sys.stderr.write("%s - %s\n" % (self.address_string(), f % a))

    # utils
    def j(self, obj, code=200, extra=None):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        for k, v in (extra or {}).items(): self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def html(self, s, code=200):
        b = s.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try: return json.loads(self.rfile.read(n) or b"{}")
        except Exception: return {}

    def uid(self):
        ck = self.headers.get("Cookie") or ""
        for p in ck.split(";"):
            k, _, v = p.strip().partition("=")
            if k == "sd" :
                u = parse_token(v)
                if u: return u
        return None

    def need(self):
        u = self.uid()
        if not u:
            self.j({"error": "unauthorized"}, 401)
        return u

    # ---------------- GET ----------------
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        p = u.path

        if p == "/":
            self.html(PAGE)
            return
        if p.startswith("/s/"):
            self.share_page(p[3:].split("/")[0], q)
            return

        if p == "/api/auth/me":
            uid = self.uid()
            if not uid: return self.j({"user": None})
            c = db(); row = c.execute("SELECT id,username,role FROM users WHERE id=?", (uid,)).fetchone(); c.close()
            return self.j({"user": dict(row) if row else None})

        uid = self.need()
        if not uid: return

        if p == "/api/storage":
            return self.j(disk_usage())

        if p == "/api/sources":
            return self.j({"sources": [{"id": k, "name": v.get("name", k)} for k, v in SOURCES.items()]})

        if p == "/api/fs/list":
            src = q.get("src", ["local"])[0]
            path = q.get("path", ["/"])[0]
            try:
                if src == "local": return self.j({"entries": list_dir(path), "path": path})
                if src in SOURCES: return self.j({"entries": dav_list(src, path), "path": path})
                return self.j({"error": "bad source"}, 400)
            except Exception as e:
                return self.j({"error": str(e)}, 500)

        if p == "/api/fs/search":
            kw = (q.get("q", [""])[0] or "").strip().lower()
            if not kw: return self.j({"entries": []})
            res = []
            for dp, dns, fns in os.walk(ROOT):
                for n in dns + fns:
                    if kw in n.lower():
                        e = entry(dp, n)
                        if e: res.append(e)
                    if len(res) >= 200: break
                if len(res) >= 200: break
            return self.j({"entries": res})

        if p == "/api/fs/download":
            path = q.get("path", [""])[0]
            inline = q.get("inline", ["0"])[0] == "1"
            src = q.get("src", ["local"])[0]
            if src != "local":
                return self.proxy_dav_download(src, path)
            try:
                fp = safe(path)
                if os.path.isdir(fp): return self.j({"error": "is dir"}, 400)
                size = os.path.getsize(fp)
                name = os.path.basename(fp)
                ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                disp = "inline" if inline else "attachment"
                self.send_header("Content-Disposition", "%s; filename*=UTF-8''%s" % (disp, urllib.parse.quote(name)))
                self.send_header("Content-Length", str(size))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                with open(fp, "rb") as f:
                    while True:
                        ch = f.read(256 * 1024)
                        if not ch: break
                        self.wfile.write(ch)
            except Exception as e:
                try: self.j({"error": str(e)}, 500)
                except Exception: pass
            return

        if p == "/api/trash/list":
            c = db(); rows = c.execute("SELECT * FROM trash WHERE owner=? ORDER BY deleted_at DESC", (uid,)).fetchall(); c.close()
            return self.j({"items": [dict(r) for r in rows]})

        if p == "/api/share/list":
            c = db(); rows = c.execute("SELECT * FROM shares WHERE owner=? ORDER BY created_at DESC", (uid,)).fetchall(); c.close()
            return self.j({"items": [dict(r) for r in rows]})

        return self.j({"error": "not found"}, 404)

    def proxy_dav_download(self, src, path):
        if src not in SOURCES: return self.j({"error": "bad source"}, 400)
        s = SOURCES[src]
        url = s["url"] + urllib.parse.quote(path.lstrip("/"))
        r = urllib.request.Request(url, method="GET")
        r.add_header("Authorization", "Basic " + base64.b64encode(("%s:%s" % (s["user"], s["pass"])).encode()).decode())
        try:
            with urllib.request.urlopen(r, timeout=60) as resp:
                self.send_response(200)
                self.send_header("Content-Type", resp.headers.get("Content-Type", "application/octet-stream"))
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(os.path.basename(path)))
                cl = resp.headers.get("Content-Length")
                if cl: self.send_header("Content-Length", cl)
                self.end_headers()
                while True:
                    ch = resp.read(256 * 1024)
                    if not ch: break
                    self.wfile.write(ch)
        except Exception as e:
            try: self.j({"error": str(e)}, 500)
            except Exception: pass

    # ---------------- POST ----------------
    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        p = u.path

        if p == "/api/auth/login":
            d = self.body()
            un = (d.get("username") or "").strip()
            pw = d.get("password") or ""
            c = db(); row = c.execute("SELECT * FROM users WHERE username=?", (un,)).fetchone(); c.close()
            if not row or not verify_pwd(pw, row["pwd"]):
                return self.j({"error": "用户名或密码错误"}, 403)
            tok = make_token(row["id"])
            return self.j({"ok": True, "user": {"id": row["id"], "username": row["username"], "role": row["role"]}},
                          extra={"Set-Cookie": "sd=%s; Path=/; HttpOnly; Max-Age=2592000; SameSite=Lax" % tok})

        if p == "/api/auth/logout":
            return self.j({"ok": True}, extra={"Set-Cookie": "sd=; Path=/; Max-Age=0"})

        if p.startswith("/s/") and p.endswith("/verify"):
            tok = p[3:].split("/")[0]
            d = self.body()
            c = db(); row = c.execute("SELECT * FROM shares WHERE token=?", (tok,)).fetchone(); c.close()
            if not row: return self.j({"error": "not found"}, 404)
            if row["pwd"] and not verify_pwd(d.get("password") or "", row["pwd"]):
                return self.j({"error": "密码错误"}, 403)
            return self.j({"ok": True}, extra={"Set-Cookie": "sp_%s=%s; Path=/s/%s; Max-Age=86400; HttpOnly" % (tok, sign("share:" + tok), tok,)})

        uid = self.need()
        if not uid: return

        if p == "/api/fs/upload":
            path = q.get("path", ["/"])[0]
            name = q.get("name", [""])[0]
            if not name: return self.j({"error": "bad name"}, 400)
            try:
                d = safe(path); os.makedirs(d, exist_ok=True)
                fp = os.path.join(d, os.path.basename(name))
                remain = int(self.headers.get("Content-Length") or 0)
                with open(fp, "wb") as f:
                    while remain > 0:
                        ch = self.rfile.read(min(256 * 1024, remain))
                        if not ch: break
                        f.write(ch); remain -= len(ch)
                return self.j({"ok": True, "entry": entry(d, os.path.basename(name))})
            except Exception as e:
                return self.j({"error": str(e)}, 500)

        if p == "/api/fs/mkdir":
            d = self.body(); path = d.get("path", "/"); name = (d.get("name") or "").strip()
            if not name: return self.j({"error": "bad name"}, 400)
            try:
                os.makedirs(os.path.join(safe(path), name), exist_ok=True)
                return self.j({"ok": True})
            except Exception as e:
                return self.j({"error": str(e)}, 500)

        if p == "/api/fs/rename":
            d = self.body(); path = d.get("path", ""); name = (d.get("name") or "").strip()
            try:
                sp = safe(path); dp = os.path.join(os.path.dirname(sp), name)
                if os.path.exists(dp): return self.j({"error": "同名文件已存在"}, 400)
                os.rename(sp, dp)
                return self.j({"ok": True})
            except Exception as e:
                return self.j({"error": str(e)}, 500)

        if p == "/api/fs/move":
            d = self.body(); src = d.get("src", ""); dst = d.get("dst", "/")
            try:
                sp = safe(src); dd = safe(dst)
                if not os.path.isdir(dd): return self.j({"error": "目标不是目录"}, 400)
                shutil.move(sp, os.path.join(dd, os.path.basename(sp)))
                return self.j({"ok": True})
            except Exception as e:
                return self.j({"error": str(e)}, 500)

        if p == "/api/fs/delete":
            d = self.body(); paths = d.get("paths") or []
            c = db(); ok = 0
            for path in paths:
                try:
                    sp = safe(path)
                    if not os.path.exists(sp): continue
                    name = "%d_%s_%s" % (uid, int(time.time()), os.path.basename(sp))
                    os.makedirs(TRASH_DIR, exist_ok=True)
                    shutil.move(sp, os.path.join(TRASH_DIR, name))
                    c.execute("INSERT INTO trash(owner,original_path,trash_name,deleted_at) VALUES(?,?,?,?)",
                              (uid, path, name, int(time.time())))
                    ok += 1
                except Exception:
                    pass
            c.commit(); c.close()
            return self.j({"ok": True, "deleted": ok})

        if p == "/api/trash/restore":
            d = self.body(); tid = d.get("id")
            c = db(); row = c.execute("SELECT * FROM trash WHERE id=? AND owner=?", (tid, uid)).fetchone()
            if not row: c.close(); return self.j({"error": "not found"}, 404)
            srcp = os.path.join(TRASH_DIR, row["trash_name"])
            dstp = os.path.join(ROOT, row["original_path"].lstrip("/"))
            os.makedirs(os.path.dirname(dstp), exist_ok=True)
            try:
                if os.path.exists(dstp):
                    base, ext = os.path.splitext(dstp)
                    dstp = base + "_restored" + ext
                shutil.move(srcp, dstp)
                c.execute("DELETE FROM trash WHERE id=?", (tid,)); c.commit(); c.close()
                return self.j({"ok": True})
            except Exception as e:
                c.close(); return self.j({"error": str(e)}, 500)

        if p == "/api/trash/purge":
            d = self.body(); tid = d.get("id")
            c = db(); row = c.execute("SELECT * FROM trash WHERE id=? AND owner=?", (tid, uid)).fetchone()
            if not row: c.close(); return self.j({"error": "not found"}, 404)
            p2 = os.path.join(TRASH_DIR, row["trash_name"])
            try:
                shutil.rmtree(p2) if os.path.isdir(p2) else os.unlink(p2)
            except Exception: pass
            c.execute("DELETE FROM trash WHERE id=?", (tid,)); c.commit(); c.close()
            return self.j({"ok": True})

        if p == "/api/trash/empty":
            c = db(); rows = c.execute("SELECT * FROM trash WHERE owner=?", (uid,)).fetchall()
            for r in rows:
                p2 = os.path.join(TRASH_DIR, r["trash_name"])
                try: shutil.rmtree(p2) if os.path.isdir(p2) else os.unlink(p2)
                except Exception: pass
            c.execute("DELETE FROM trash WHERE owner=?", (uid,)); c.commit(); c.close()
            return self.j({"ok": True})

        if p == "/api/share/create":
            d = self.body(); path = d.get("path", ""); pw = d.get("password") or ""
            days = int(d.get("days") or 0); maxdl = int(d.get("max_downloads") or 0)
            if not path: return self.j({"error": "bad path"}, 400)
            tok = secrets.token_urlsafe(12)
            c = db()
            c.execute("INSERT INTO shares(token,path,owner,pwd,expires_at,created_at,max_downloads) VALUES(?,?,?,?,?,?,?)",
                      (tok, path, uid, hash_pwd(pw) if pw else "", int(time.time()) + days * 86400 if days else 0, int(time.time()), maxdl))
            c.commit(); c.close()
            host = os.environ.get("CLOUDNEST_BASE_URL") or ("http://" + (self.headers.get("Host") or "localhost"))
            return self.j({"ok": True, "token": tok, "url": host.rstrip("/") + "/s/" + tok})

        if p == "/api/share/delete":
            d = self.body(); sid = d.get("id")
            c = db(); c.execute("DELETE FROM shares WHERE id=? AND owner=?", (sid, uid)); c.commit(); c.close()
            return self.j({"ok": True})

        return self.j({"error": "not found"}, 404)

    # ---------------- share page ----------------
    def share_page(self, tok, q):
        c = db(); row = c.execute("SELECT * FROM shares WHERE token=?", (tok,)).fetchone(); c.close()
        if not row:
            return self.html("<h1 style='font-family:sans-serif'>分享不存在</h1>", 404)
        if row["expires_at"] and time.time() > row["expires_at"]:
            return self.html("<h1 style='font-family:sans-serif'>分享已过期</h1>", 410)
        if row["max_downloads"] and row["downloads"] >= row["max_downloads"]:
            return self.html("<h1 style='font-family:sans-serif'>下载次数已用完</h1>", 410)
        ck = ""
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "sp_" + tok: ck = v
        need_pw = bool(row["pwd"])
        authed = (not need_pw) or hmac.compare_digest(ck, sign("share:" + tok))
        path = row["path"]
        name = os.path.basename(path.rstrip("/")) or "文件"
        if not authed:
            return self.html(SHARE_PW_HTML.replace("{{TOKEN}}", tok).replace("{{NAME}}", name))
        # download
        if q.get("dl"):
            fp = safe(path)
            if os.path.isdir(fp):
                import io, zipfile
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
                    for dp, dns, fns in os.walk(fp):
                        for f in fns:
                            full = os.path.join(dp, f)
                            z.write(full, os.path.relpath(full, fp))
                data = buf.getvalue()
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(name + ".zip"))
                self.send_header("Content-Length", str(len(data)))
                self.end_headers(); self.wfile.write(data)
            else:
                size = os.path.getsize(fp)
                self.send_response(200)
                self.send_header("Content-Type", mimetypes.guess_type(name)[0] or "application/octet-stream")
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(name))
                self.send_header("Content-Length", str(size))
                self.end_headers()
                with open(fp, "rb") as f:
                    while True:
                        ch = f.read(256 * 1024)
                        if not ch: break
                        self.wfile.write(ch)
                c2 = db(); c2.execute("UPDATE shares SET downloads=downloads+1 WHERE token=?", (tok,)); c2.commit(); c2.close()
            return
        size = 0
        try:
            fp = safe(path)
            size = os.path.getsize(fp) if not os.path.isdir(fp) else 0
        except Exception:
            pass
        return self.html(SHARE_HTML.replace("{{NAME}}", name).replace("{{SIZE}}", human(size)).replace("{{TOKEN}}", tok)
                         .replace("{{EXP}}", time.strftime("%Y-%m-%d %H:%M", time.localtime(row["expires_at"])) if row["expires_at"] else "永久"))

PAGE = open(os.path.join(BASE, "index.html"), encoding="utf-8").read()
SHARE_HTML = open(os.path.join(BASE, "share.html"), encoding="utf-8").read()
SHARE_PW_HTML = open(os.path.join(BASE, "share_pw.html"), encoding="utf-8").read()

init_db()

if __name__ == "__main__":
    os.makedirs(ROOT, exist_ok=True); os.makedirs(TRASH_DIR, exist_ok=True)
    s = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    print("Cloudnest listening on :%d, files in %s" % (PORT, ROOT), flush=True)
    s.serve_forever()
