"""Local & Heroku web UI for fb.py. Run:  python fb_ui.py --open"""
import argparse
import hashlib
import hmac
import http.cookies
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import fb_storage
from fb_core import (
    BASE,
    COOKIES_FILE,
    DATA_DIR,
    PROFILES_FILE,
    REACTIONS,
    SHOT_DIR,
    get_c_user,
    load_config,
    parse_cookies,
    parse_proxy_config,
    sync_from_cloud,
)

PORT = int(os.environ.get("PORT") or os.environ.get("FB_UI_PORT") or "8800")
HOST = (os.environ.get("HOST") or ("0.0.0.0" if (os.environ.get("PORT") or os.environ.get("DYNO")) else "127.0.0.1")).strip()
TOKEN = secrets.token_hex(16)
LOGIN_PASSWORD = (os.environ.get("LOGIN_PASSWORD") or "").strip()
AUTH_REQUIRED = bool(LOGIN_PASSWORD)
SESSION_COOKIE = "fb_studio_session"
SESSION_TTL_SEC = 7 * 86400
_LOGIN_FAILS = {}
_LOGIN_LOCK = threading.Lock()

JOBS = {}
MAX_JOBS = 50
JOBS_LOCK = threading.RLock()
RUN_LOCK = threading.Lock()  # one run at a time (shared state.json / profiles.json)
URL_RE = re.compile(r"^https://([\w-]+\.)*(facebook\.com|fb\.com|fb\.watch)/\S+$", re.I)
ANY_URL_RE = re.compile(r"^https?://\S+$", re.I)
MAX_BODY = 1_000_000
MAX_UPLOAD_BODY = 25 * 1024 * 1024
MAX_POST_IMAGES = 10
MAX_STAGED_IMAGES = 100
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".jfif", ".avif"}
MEDIA_ID_RE = re.compile(r"^[a-f0-9]{32}\.(jpg|jpeg|png|webp|gif|bmp|jfif|avif)$", re.I)
SHOT_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+\.png$")
MEDIA_DIR = DATA_DIR / ".post_media"

PAGE_FILE = BASE / "ui.html"

LOGIN_PAGE_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>FB Studio — Sign In</title>
<style>
:root{--bg:#f4f6fa;--surface:#fff;--border:rgba(15,23,42,.1);--text:#0f172a;--muted:#64748b;--accent:#1877f2;--err:#e11d48}
@media(prefers-color-scheme:dark){:root{--bg:#090c12;--surface:#111622;--border:rgba(148,163,184,.16);--text:#f1f5f9;--muted:#94a3b8;--accent:#3b82f6;--err:#fb7185}}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;padding:20px;background:var(--bg);color:var(--text);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,sans-serif}
.card{width:100%;max-width:380px;background:var(--surface);border:1px solid var(--border);border-radius:20px;padding:28px 24px;box-shadow:0 18px 44px -14px rgba(0,0,0,.22)}
.mark{width:44px;height:44px;border-radius:13px;background:linear-gradient(145deg,#2d8cff,#1464d0);color:#fff;display:grid;place-items:center;margin:0 auto 14px;box-shadow:0 6px 18px rgba(24,119,242,.35)}
.mark svg{width:22px;height:22px;stroke:currentColor;fill:none;stroke-width:2}
h1{margin:0 0 4px;text-align:center;font-size:20px}
p{margin:0 0 20px;text-align:center;font-size:13px;color:var(--muted)}
input{width:100%;height:44px;padding:0 14px;border-radius:12px;border:1px solid var(--border);background:var(--bg);color:var(--text);font:inherit;outline:none}
input:focus{border-color:var(--accent)}
button{width:100%;height:44px;margin-top:12px;border:0;border-radius:12px;background:linear-gradient(180deg,#2684ff,#1877f2);color:#fff;font:inherit;font-weight:700;cursor:pointer}
button:disabled{opacity:.6;cursor:not-allowed}
.err{margin-top:10px;text-align:center;font-size:13px;color:var(--err);min-height:18px}
</style>
</head>
<body>
<form class="card" id="f">
  <div class="mark"><svg viewBox="0 0 24 24"><path d="M13 2 4 14h7l-1 8 10-12h-7z"/></svg></div>
  <h1>FB Studio</h1>
  <p>Enter dashboard password to continue</p>
  <input type="password" id="pw" placeholder="Password" autocomplete="current-password" required autofocus>
  <button type="submit" id="btn">Sign in</button>
  <div class="err" id="err"></div>
</form>
<script>
document.getElementById("f").onsubmit=async e=>{
  e.preventDefault();
  const btn=document.getElementById("btn"),err=document.getElementById("err");
  btn.disabled=true;err.textContent="";
  try{
    const r=await fetch("/api/login",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({password:document.getElementById("pw").value})});
    const j=await r.json();
    if(!r.ok||!j.ok){err.textContent=j.error||"Invalid password";btn.disabled=false;return}
    location.href="/";
  }catch{err.textContent="Connection error";btn.disabled=false}
};
</script>
</body>
</html>"""


def _session_key():
    base = (os.environ.get("SESSION_SECRET") or LOGIN_PASSWORD or TOKEN).strip()
    return hashlib.sha256((base + ":fb_studio_session").encode("utf-8")).digest()


def _sign_session(exp_ts):
    msg = str(int(exp_ts)).encode("ascii")
    sig = hmac.new(_session_key(), msg, hashlib.sha256).hexdigest()
    return f"{int(exp_ts)}.{sig}"


def _verify_session(cookie_val):
    if not cookie_val or "." not in cookie_val:
        return False
    raw_exp, _, sig = cookie_val.partition(".")
    try:
        exp_ts = int(raw_exp)
    except ValueError:
        return False
    if exp_ts < time.time():
        return False
    expected = hmac.new(_session_key(), raw_exp.encode("ascii"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def _check_password(candidate):
    if not AUTH_REQUIRED:
        return True
    if not isinstance(candidate, str) or not candidate:
        return False
    h1 = hashlib.sha256(candidate.encode("utf-8")).digest()
    h2 = hashlib.sha256(LOGIN_PASSWORD.encode("utf-8")).digest()
    return hmac.compare_digest(h1, h2)


def _is_login_throttled(ip):
    now = time.time()
    with _LOGIN_LOCK:
        hits = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < 300]
        _LOGIN_FAILS[ip] = hits
        return len(hits) >= 8


def _record_login_fail(ip):
    now = time.time()
    with _LOGIN_LOCK:
        hits = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < 300]
        hits.append(now)
        _LOGIN_FAILS[ip] = hits


def _clear_login_fails(ip):
    with _LOGIN_LOCK:
        _LOGIN_FAILS.pop(ip, None)


def _prune_media():
    if not MEDIA_DIR.exists():
        return
    cutoff = time.time() - 86400
    for p in MEDIA_DIR.iterdir():
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            pass


def save_uploaded_image(filename, raw_bytes):
    if not raw_bytes:
        raise ValueError("Empty image file.")
    if len(raw_bytes) > MAX_UPLOAD_BODY:
        raise ValueError("Image is too large (max 25 MB).")
    safe_name = Path(filename or "image.jpg").name
    ext = Path(safe_name).suffix.lower()
    if ext not in IMAGE_EXTS:
        raise ValueError(f"Unsupported image format: {ext or 'unknown'} (use JPG, PNG, WebP, GIF).")
    MEDIA_DIR.mkdir(exist_ok=True)
    _prune_media()
    media_id = f"{uuid.uuid4().hex}{ext}"
    (MEDIA_DIR / media_id).write_bytes(raw_bytes)
    return {"id": media_id, "name": safe_name, "size": len(raw_bytes)}


def delete_uploaded_image(media_id):
    if not isinstance(media_id, str) or not MEDIA_ID_RE.match(media_id):
        return False
    p = MEDIA_DIR / media_id
    if p.is_file():
        try:
            p.unlink()
            return True
        except OSError:
            return False
    return False


def _stage_job_images(media_ids, cleanup, cache=None):
    if not isinstance(media_ids, list):
        raise ValueError("Invalid images list.")
    if len(media_ids) > MAX_POST_IMAGES:
        raise ValueError(f"Too many images in a single post (max {MAX_POST_IMAGES}).")
    staged = []
    for mid in media_ids:
        if not isinstance(mid, str) or not MEDIA_ID_RE.match(mid):
            raise ValueError("Invalid uploaded image ID.")
        if cache is not None and mid in cache:
            staged.append(cache[mid])
            continue
        src = MEDIA_DIR / mid
        if not src.is_file():
            raise ValueError("Uploaded image expired or missing — please re-add the photo.")
        ext = src.suffix.lower()
        tf = tempfile.NamedTemporaryFile(suffix=ext, prefix="post_img_", dir=str(MEDIA_DIR), delete=False)
        tf.close()
        shutil.copyfile(src, tf.name)
        cleanup.append(tf.name)
        if cache is not None:
            cache[mid] = tf.name
        staged.append(tf.name)
    return staged


def cookie_info():
    info = {"exists": COOKIES_FILE.exists(), "valid": False, "user": "", "expires": "", "expired": False}
    if not info["exists"]:
        return info
    try:
        cookies = parse_cookies(COOKIES_FILE)
    except BaseException:
        return info
    info["user"] = get_c_user(cookies)
    xs = next((c for c in cookies if c["name"] == "xs"), None)
    info["valid"] = bool(info["user"] and xs)
    exp = xs.get("expires") if xs else None
    if exp:
        info["expires"] = time.strftime("%Y-%m-%d", time.localtime(exp))
        info["expired"] = exp < time.time()
    return info


def load_profiles():
    try:
        d = json.loads(PROFILES_FILE.read_text(encoding="utf-8"))
        if d.get("c_user") != cookie_info()["user"]:
            return []
        return list((d.get("profiles") or {}).keys())
    except Exception:
        return []


def save_cookies(text):
    text = (text or "").strip()
    if not text:
        raise ValueError("Cookies are empty.")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = DATA_DIR / "cookies.json.new"
    tmp.write_text(text, encoding="utf-8")
    try:
        try:
            cookies = parse_cookies(tmp)
        except (SystemExit, ValueError) as e:
            raise ValueError("Could not read these cookies (not valid JSON / cookie string).") from e
        names = {c["name"] for c in cookies}
        missing = [n for n in ("c_user", "xs") if n not in names]
        if missing:
            raise ValueError("Missing required cookie(s): " + ", ".join(missing))
        if COOKIES_FILE.exists():
            shutil.copyfile(COOKIES_FILE, DATA_DIR / "cookies_backup.json")
        os.replace(tmp, COOKIES_FILE)
        fb_storage.push_text("cookies.json", text)
        return get_c_user(cookies)
    finally:
        if tmp.exists():
            tmp.unlink()


def build_commands(d):
    cinfo = cookie_info()
    if not cinfo["valid"]:
        raise ValueError("Add valid cookies first.")
    action = (d.get("action") or "post").strip().lower()
    if action not in ("post", "join", "publish"):
        raise ValueError("Unknown action.")
    urls = d.get("urls") or []
    react = d.get("react") or ""
    raw_comments = d.get("comments")
    if isinstance(raw_comments, list):
        comments = [str(c).strip() for c in raw_comments if isinstance(c, str) and c.strip()]
    else:
        single = (d.get("comment") or "").strip()
        comments = [single] if single else []
    profiles = list(dict.fromkeys(d.get("profiles") or []))
    fast = bool(d.get("fast", False))
    anti_spam = d.get("anti_spam", True)
    known = set(load_profiles()) | {"@main"}
    if not profiles or any(p not in known for p in profiles):
        raise ValueError("Pick at least one valid account or Page.")

    dest = (d.get("dest") or "wall").strip().lower()
    if action == "publish":
        if dest not in ("wall", "groups"):
            raise ValueError("Unknown post destination.")
        if dest == "groups":
            if not urls:
                raise ValueError("Paste at least one group link.")
            for u in urls:
                if not isinstance(u, str) or not URL_RE.match(u):
                    raise ValueError(f"Not a valid Facebook group link: {str(u)[:80]}")
        else:
            urls = []
        pub_text = (d.get("text") or "").strip()
        raw_texts = d.get("texts")
        if isinstance(raw_texts, list):
            pub_texts = [str(x).strip() for x in raw_texts if isinstance(x, str) and x.strip()]
        else:
            pub_texts = []
        pub_link = (d.get("link") or "").strip()
        if pub_link and not ANY_URL_RE.match(pub_link):
            raise ValueError("Link must start with http:// or https://.")
        raw_images = d.get("images") or []
        raw_posts = d.get("posts")
        pub_plan = []
        slot_count = len(profiles) * (len(urls) if dest == "groups" else 1)
        if isinstance(raw_posts, list) and raw_posts:
            for item in raw_posts[:slot_count]:
                if not isinstance(item, dict):
                    continue
                it_text = (item.get("text") or "").strip()
                it_link = (item.get("link") if item.get("link") is not None else pub_link) or ""
                it_link = str(it_link).strip()
                if it_link and not ANY_URL_RE.match(it_link):
                    raise ValueError("Link must start with http:// or https://.")
                it_imgs = item.get("images") or []
                if it_text or it_link or it_imgs:
                    pub_plan.append({"text": it_text, "link": it_link, "images": it_imgs})
        if not pub_plan and not pub_text and not pub_texts and not pub_link and not raw_images:
            raise ValueError("Add post text, a link, and/or at least one image.")
        if pub_texts:
            pub_texts = pub_texts[:slot_count]
    else:
        if not urls:
            raise ValueError("Paste at least one link.")
        for u in urls:
            if not isinstance(u, str) or not URL_RE.match(u):
                raise ValueError(f"Not a valid Facebook link: {str(u)[:80]}")
        if action != "join":
            if react and react not in REACTIONS:
                raise ValueError("Bad reaction.")
            if not react and not comments:
                raise ValueError("Choose a reaction and/or add comments.")
            if comments:
                comments = comments[:len(profiles)]

    cleanup = []
    flags = []
    if fast:
        flags.append("--fast")
    if action == "post" and anti_spam is False:
        flags.append("--no-anti-spam")
    if len(profiles) > 20:
        tf = tempfile.NamedTemporaryFile(mode="w", suffix=".json", prefix=".targets_", dir=str(DATA_DIR),
                                         delete=False, encoding="utf-8")
        json.dump(profiles, tf, ensure_ascii=False)
        tf.close()
        cleanup.append(tf.name)
        base = [sys.executable, "-u", str(BASE / "fb.py"), *flags, f"--as-file={tf.name}"]
    else:
        base = [sys.executable, "-u", str(BASE / "fb.py"), *flags] + [f"--as={p}" for p in profiles]
    if action == "join":
        return [base + ["join", *urls]], cleanup
    if action == "publish":
        pub_args = []
        if pub_plan:
            img_cache = {}
            resolved_plan = []
            for item in pub_plan:
                staged_imgs = _stage_job_images(item["images"], cleanup, cache=img_cache) if item["images"] else []
                resolved_plan.append({
                    "text": item["text"],
                    "link": item["link"],
                    "images": staged_imgs,
                })
            if len(img_cache) > MAX_STAGED_IMAGES:
                raise ValueError(f"Too many unique images (max {MAX_STAGED_IMAGES}).")
            pf = tempfile.NamedTemporaryFile(mode="w", suffix=".json", prefix=".post_plan_", dir=str(DATA_DIR),
                                             delete=False, encoding="utf-8")
            json.dump(resolved_plan, pf, ensure_ascii=False)
            pf.close()
            cleanup.append(pf.name)
            pub_args.append(f"--plan-file={pf.name}")
            return [base + ["publish", *urls, *pub_args]], cleanup
        if pub_texts:
            pf = tempfile.NamedTemporaryFile(mode="w", suffix=".json", prefix=".posts_", dir=str(DATA_DIR),
                                             delete=False, encoding="utf-8")
            json.dump(pub_texts, pf, ensure_ascii=False)
            pf.close()
            cleanup.append(pf.name)
            pub_args.append(f"--texts-file={pf.name}")
        elif pub_text:
            ptf = tempfile.NamedTemporaryFile(mode="w", suffix=".txt", prefix=".post_text_", dir=str(DATA_DIR),
                                              delete=False, encoding="utf-8")
            ptf.write(pub_text)
            ptf.close()
            cleanup.append(ptf.name)
            pub_args.append(f"--text-file={ptf.name}")
        if pub_link:
            pub_args.append(f"--link={pub_link}")
        if raw_images:
            for img_path in _stage_job_images(raw_images, cleanup):
                pub_args.append(f"--image={img_path}")
        return [base + ["publish", *urls, *pub_args]], cleanup
    if comments:
        cf = tempfile.NamedTemporaryFile(mode="w", suffix=".json", prefix=".comments_", dir=str(DATA_DIR),
                                         delete=False, encoding="utf-8")
        json.dump(comments, cf, ensure_ascii=False)
        cf.close()
        cleanup.append(cf.name)
        cmd = base + ["post", urls[0]]
        if react:
            cmd.append(f"--react={react}")
        cmd.append(f"--comments-file={cf.name}")
        return [cmd], cleanup
    return [base + ["react", *urls, f"--type={react}"]], cleanup


def build_task(name):
    if name not in ("check", "profiles"):
        raise ValueError("Unknown task.")
    if not cookie_info()["valid"]:
        raise ValueError("Add valid cookies first.")
    return [[sys.executable, "-u", str(BASE / "fb.py"), name]], []


def _prune_jobs_locked():
    if len(JOBS) <= MAX_JOBS:
        return
    done_ids = sorted(
        (jid for jid, j in JOBS.items() if j["done"]),
        key=lambda jid: JOBS[jid].get("created", 0),
    )
    for jid in done_ids:
        if len(JOBS) <= MAX_JOBS:
            break
        JOBS.pop(jid, None)


def _kill_proc_tree(proc):
    if proc is None or proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            return
        except Exception:
            pass
    else:
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
            proc.wait(timeout=3)
            return
        except Exception:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                return
            except Exception:
                pass
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def cancel_job(jid=None):
    proc = None
    with JOBS_LOCK:
        job = JOBS.get(jid) if jid else next((j for j in JOBS.values() if not j["done"]), None)
        if not job or job["done"]:
            return False
        job["cancelled"] = True
        proc = job.get("proc")
    if proc is not None:
        _kill_proc_tree(proc)
    return True


def _append_line(job, line):
    with JOBS_LOCK:
        job["lines"].append(line)


def run_job(job, cmds, cleanup=None):
    try:
        with RUN_LOCK:
            env = dict(os.environ, PYTHONIOENCODING="utf-8")
            for cmd in cmds:
                with JOBS_LOCK:
                    if job["cancelled"]:
                        job["lines"].append("[cancelled by user]")
                        break
                p = subprocess.Popen(
                    cmd,
                    cwd=str(BASE),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    start_new_session=(os.name != "nt"),
                )
                kill_now = False
                with JOBS_LOCK:
                    job["proc"] = p
                    kill_now = job["cancelled"]
                if kill_now:
                    _kill_proc_tree(p)
                try:
                    for line in p.stdout:
                        _append_line(job, line.rstrip("\r\n"))
                finally:
                    p.wait()
                    with JOBS_LOCK:
                        job["proc"] = None
                        was_cancelled = job["cancelled"]
                if was_cancelled:
                    _append_line(job, "[cancelled by user]")
                    break
                _append_line(job, f"[exit code {p.returncode}]")
    finally:
        for path in cleanup or []:
            try:
                os.unlink(path)
            except OSError:
                pass
        with JOBS_LOCK:
            job["proc"] = None
            job["done"] = True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", extra_headers=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        if ctype.startswith("image/") or ctype == "application/octet-stream":
            self.send_header("Content-Type", ctype)
        else:
            self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or []):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj, extra_headers=None):
        self._send(code, json.dumps(obj), extra_headers=extra_headers)

    def _redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _client_ip(self):
        fwd = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        return fwd or (self.client_address[0] if self.client_address else "unknown")

    def _is_https(self):
        return (self.headers.get("X-Forwarded-Proto") or "").lower() == "https"

    def _session_ok(self):
        if not AUTH_REQUIRED:
            return True
        raw_cookie = self.headers.get("Cookie") or ""
        if not raw_cookie:
            return False
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(raw_cookie)
        except Exception:
            return False
        morsel = jar.get(SESSION_COOKIE)
        return bool(morsel and _verify_session(morsel.value))

    def _host_ok(self):
        if HOST != "127.0.0.1" or AUTH_REQUIRED:
            return True
        return self.headers.get("Host", "") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def _auth(self):
        if not self._host_ok():
            return False
        if AUTH_REQUIRED and not self._session_ok():
            return False
        return secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            raise ValueError("Invalid Content-Length.")
        if n < 0 or n > MAX_BODY:
            raise ValueError("Request too large.")
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path == "/health":
            return self._json(200, {
                "ok": True,
                "auth_enabled": AUTH_REQUIRED,
                "storage": fb_storage.storage_status(),
                "cookies_valid": cookie_info()["valid"],
            })
        if not self._host_ok():
            return self._json(403, {})
        if path == "/login":
            if not AUTH_REQUIRED or self._session_ok():
                return self._redirect("/")
            return self._send(200, LOGIN_PAGE_HTML, "text/html")
        if path == "/":
            if AUTH_REQUIRED and not self._session_ok():
                return self._redirect("/login")
            return self._send(200, PAGE_FILE.read_text(encoding="utf-8").replace("__TOKEN__", TOKEN), "text/html")
        if path == "/api/screenshot":
            q = urllib.parse.parse_qs(query, keep_blank_values=True)
            qtok = (q.get("token") or [""])[0]
            ok_tok = secrets.compare_digest(qtok, TOKEN) or secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN)
            if AUTH_REQUIRED and not self._session_ok():
                return self._json(401, {"error": "unauthorized"})
            if not AUTH_REQUIRED and not ok_tok:
                return self._json(403, {"error": "forbidden"})
            name = (q.get("name") or [""])[0]
            if not SHOT_NAME_RE.match(name):
                return self._json(400, {"error": "invalid screenshot name"})
            p = SHOT_DIR / name
            if not p.is_file():
                return self._json(404, {"error": "screenshot not found"})
            return self._send(200, p.read_bytes(), "image/png")
        if AUTH_REQUIRED and not self._session_ok():
            return self._json(401, {"error": "unauthorized"})
        if not self._auth():
            return self._json(403, {"error": "forbidden"})
        if path == "/api/info":
            cfg = load_config()
            return self._json(200, {
                "reactions": list(REACTIONS),
                "profiles": load_profiles(),
                "cookies": cookie_info(),
                "fast_default": bool(cfg.get("fast", False)),
                "anti_spam_default": bool(cfg.get("anti_spam", True)),
                "auth_enabled": AUTH_REQUIRED,
                "storage": fb_storage.storage_status(),
                "proxy_enabled": bool(parse_proxy_config(cfg)),
            })
        if path == "/api/status":
            q = urllib.parse.parse_qs(query, keep_blank_values=True)
            jid = (q.get("id") or [""])[0]
            raw_from = (q.get("from") or ["0"])[0]
            try:
                start = max(0, int(raw_from or 0))
            except ValueError:
                return self._json(400, {"error": "invalid 'from' parameter"})
            with JOBS_LOCK:
                job = JOBS.get(jid)
                if not job:
                    return self._json(404, {"error": "no such job"})
                lines = list(job["lines"][start:])
                done = job["done"]
                cancelled = job["cancelled"]
            return self._json(200, {
                "lines": lines,
                "next": start + len(lines),
                "done": done,
                "cancelled": cancelled,
            })
        self._json(404, {})

    def do_POST(self):
        path, _, query = self.path.partition("?")
        if not self._host_ok():
            return self._json(403, {"error": "forbidden"})
        if path == "/api/login":
            ip = self._client_ip()
            if _is_login_throttled(ip):
                return self._json(429, {"error": "Too many failed attempts. Wait 5 minutes."})
            try:
                d = self._body()
            except Exception as e:
                return self._json(400, {"error": str(e)})
            if not _check_password(d.get("password")):
                _record_login_fail(ip)
                return self._json(401, {"error": "Invalid password"})
            _clear_login_fails(ip)
            exp = int(time.time()) + SESSION_TTL_SEC
            cookie_str = f"{SESSION_COOKIE}={_sign_session(exp)}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL_SEC}"
            if self._is_https():
                cookie_str += "; Secure"
            return self._json(200, {"ok": True}, extra_headers=[("Set-Cookie", cookie_str)])
        if path == "/api/logout":
            cookie_str = f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
            if self._is_https():
                cookie_str += "; Secure"
            return self._json(200, {"ok": True}, extra_headers=[("Set-Cookie", cookie_str)])
        if AUTH_REQUIRED and not self._session_ok():
            return self._json(401, {"error": "unauthorized"})
        if not self._auth():
            return self._json(403, {"error": "forbidden"})
        if path == "/api/upload":
            try:
                try:
                    n = int(self.headers.get("Content-Length", 0))
                except (TypeError, ValueError):
                    raise ValueError("Invalid Content-Length.")
                if n <= 0 or n > MAX_UPLOAD_BODY:
                    raise ValueError("Image is empty or too large (max 25 MB).")
                q = urllib.parse.parse_qs(query, keep_blank_values=True)
                fname = (q.get("name") or ["image.jpg"])[0]
                raw = self.rfile.read(n)
                return self._json(200, {"ok": True, **save_uploaded_image(fname, raw)})
            except Exception as e:
                return self._json(400, {"error": str(e)})
        try:
            d = self._body()
            if path == "/api/cookies":
                return self._json(200, {"ok": True, "user": save_cookies(d.get("text"))})
            if path == "/api/upload/delete":
                return self._json(200, {"ok": True, "deleted": delete_uploaded_image(d.get("id"))})
            if path == "/api/cancel":
                return self._json(200, {"ok": True, "cancelled": cancel_job(d.get("id"))})
            if path == "/api/run":
                cmds, cleanup = build_commands(d)
            elif path == "/api/task":
                cmds, cleanup = build_task(d.get("task"))
            else:
                return self._json(404, {"error": "not found"})
        except Exception as e:
            return self._json(400, {"error": str(e)})
        jid = uuid.uuid4().hex
        job = {"lines": [], "done": False, "cancelled": False, "proc": None, "created": time.time()}
        with JOBS_LOCK:
            JOBS[jid] = job
            _prune_jobs_locked()
        threading.Thread(target=run_job, args=(job, cmds, cleanup), daemon=True).start()
        self._json(200, {"id": jid})


def main():
    global PORT, HOST
    ap = argparse.ArgumentParser(description="Local & Heroku web UI for fb.py")
    ap.add_argument("--host", default=HOST, help="bind host (default 127.0.0.1 locally, 0.0.0.0 on Heroku)")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--open", action="store_true", help="open browser automatically once server is listening")
    args = ap.parse_args()
    HOST = args.host
    PORT = args.port

    restored = sync_from_cloud()
    st = fb_storage.storage_status()
    if st["enabled"]:
        print(
            f"[storage] PostgreSQL persistence active (encrypted={st['encrypted']}, restored={list(restored.keys())})",
            flush=True,
        )

    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    shown_host = "127.0.0.1" if HOST == "0.0.0.0" else HOST
    url = f"http://{shown_host}:{PORT}"
    print(f"UI running: {url} (bind={HOST}:{PORT}, auth={'on' if AUTH_REQUIRED else 'off'})  (Ctrl+C to stop)", flush=True)
    if args.open and HOST == "127.0.0.1":
        threading.Timer(0.25, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
