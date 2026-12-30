import json
import os
import random
import re
import sys
import tempfile
import threading
import time
from datetime import date, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

import fb_storage

BASE = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("FB_DATA_DIR") or str(BASE)).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
COOKIES_FILE = DATA_DIR / "cookies.json"
CONFIG_FILE = DATA_DIR / "config.json"
BASE_CONFIG_FILE = BASE / "config.json"
STATE_FILE = DATA_DIR / "state.json"
PROFILES_FILE = DATA_DIR / "profiles.json"
LOG_FILE = DATA_DIR / "actions.log"
TOKEN_FILE = DATA_DIR / ".server_token"
SHOT_DIR = DATA_DIR / "screenshots"

IS_HEROKU = bool(os.environ.get("DYNO"))
IS_LOW_RAM = bool(IS_HEROKU or os.environ.get("LOW_RAM", "").strip().lower() in ("1", "true", "yes"))

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_CONFIG = {
    "headless": True,
    "delay_min": 8,
    "delay_max": 25,
    "typing_delay_ms": [65, 165],
    "max_parallel_contexts": 2,
    "profile_delay": [3, 7],
    "comment_delay": [12, 25],
    "join_delay": [8, 16],
    "post_delay": [15, 30],
    "action_retries": 3,
    "anti_spam": True,
    "emoji_min": 4,
    "emoji_max": 5,
}

REACTIONS = {
    "like": "Like",
    "love": "Love",
    "care": "Care",
    "haha": "Haha",
    "wow": "Wow",
    "sad": "Sad",
    "angry": "Angry",
}

EMOJI_LIST = (
    "❤️", "🔥", "😊", "😍", "👏", "👍", "✨", "🙌", "💯", "🌟",
    "🤩", "🥰", "🎉", "🎈", "🚀", "💎", "🌈", "🌸", "☀️", "🍀",
    "💪", "😎", "😉", "😁", "😃", "😇", "🥳", "🤟", "💖", "💙",
    "💚", "💜", "🧡", "💛", "🫶", "👌", "✌️", "🤙", "💐", "🌺",
    "🌻", "⭐", "⚡", "💫", "🎯", "🏆", "👑", "🎶",
)

_SPINTAX_RE = re.compile(r"\{([^{}]+)\}")
_INVISIBLE_CHARS = ("\u200b", "\u200c", "\u2060")
_TAIL_MARKS = ("", "", "", "!", "!!", ".", "~")
_SPECIAL_TOKEN_RE = re.compile(r"^(https?://|www\.|#|@)", re.I)

ACTIONS = ("check", "react", "comment", "join", "add", "message", "post", "publish")

CAPTURE = None
_LOG_LOCK = threading.Lock()
_STATE_LOCK = threading.RLock()
STORE_LOCK = threading.RLock()


def _atomic_write_text(path, text):
    path = Path(path)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = tf.name
            tf.write(text)
            tf.flush()
            try:
                os.fsync(tf.fileno())
            except OSError:
                pass
        for attempt in range(4):
            try:
                os.replace(tmp_path, path)
                tmp_path = None
                return
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.025 * (attempt + 1))
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


class IdentityRejectedError(RuntimeError):
    pass


class RateLimitError(RuntimeError):
    pass


def set_capture(buf):
    global CAPTURE
    CAPTURE = buf


def get_capture():
    return CAPTURE


def log(msg):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    with _LOG_LOCK:
        print(line)
        if CAPTURE is not None:
            CAPTURE.append(line)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def _safe_int(val, default):
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _parse_range(raw, default_lo, default_hi):
    try:
        if isinstance(raw, (list, tuple)) and len(raw) >= 2:
            lo = max(0.0, float(raw[0]))
            hi = max(lo, float(raw[1]))
            return lo, hi
    except (TypeError, ValueError):
        pass
    return default_lo, default_hi


def get_comment_delay(cfg=None):
    c = cfg or {}
    raw = c.get("comment_delay", c.get("comment_jitter"))
    return _parse_range(raw, 12.0, 25.0)


def get_profile_delay(cfg=None):
    return _parse_range((cfg or {}).get("profile_delay"), 3.0, 7.0)


def get_join_delay(cfg=None):
    return _parse_range((cfg or {}).get("join_delay"), 8.0, 16.0)


def get_post_delay(cfg=None):
    return _parse_range((cfg or {}).get("post_delay"), 15.0, 30.0)


def get_action_retries(cfg=None):
    return max(1, min(5, _safe_int((cfg or {}).get("action_retries", 3), 3)))


def randomize_text(text, cfg=None):
    if not text or not isinstance(text, str):
        return text
    res = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not res:
        return text
    c = cfg if isinstance(cfg, dict) else {}
    if not c.get("anti_spam", True):
        return res
    if "||" in res:
        variants = [v.strip() for v in res.split("||") if v.strip()]
        if variants:
            res = random.choice(variants)
    for _ in range(32):
        m = _SPINTAX_RE.search(res)
        if not m:
            break
        opts = [o.strip() for o in m.group(1).split("|") if o.strip()]
        chosen = random.choice(opts) if opts else ""
        res = res[:m.start()] + chosen + res[m.end():]
    res = re.sub(r"[ \t]{2,}", " ", res).strip()
    parts = res.split()
    last_tok = parts[-1] if parts else ""
    if (
        res
        and res[-1] not in ("!", "?", ".", "~", "।", ",", ";", ":", ")", "]", "}")
        and not _SPECIAL_TOKEN_RE.match(last_tok)
    ):
        mark = random.choice(_TAIL_MARKS)
        if mark:
            res = f"{res}{mark}"
    e_min = max(0, min(len(EMOJI_LIST), _safe_int(c.get("emoji_min", 4), 4)))
    e_max = max(e_min, min(len(EMOJI_LIST), _safe_int(c.get("emoji_max", 5), 5)))
    if e_max > 0:
        count = random.randint(e_min, e_max)
        if count > 0:
            picked = random.sample(EMOJI_LIST, count)
            random.shuffle(picked)
            sep = random.choice(("", "", " "))
            mode = random.choice(("suffix", "suffix", "prefix", "both", "split_lr"))
            if mode == "prefix":
                res = f"{sep.join(picked)} {res}"
            elif mode == "suffix":
                res = f"{res} {sep.join(picked)}"
            elif mode == "both":
                cut = random.randint(1, count - 1) if count > 1 else 1
                left = sep.join(picked[:cut])
                right = sep.join(picked[cut:])
                res = " ".join(part for part in (left, res, right) if part)
            else:
                words = res.split(" ")
                if len(words) >= 3 and count >= 3:
                    mid_idx = random.randint(1, len(words) - 1)
                    words.insert(mid_idx, picked[0])
                    rest = picked[1:]
                    cut = random.randint(1, len(rest))
                    left = sep.join(rest[:cut]) if random.random() < 0.5 else ""
                    right = sep.join(rest[cut:] if left else rest)
                    body = " ".join(words)
                    res = " ".join(part for part in (left, body, right) if part)
                else:
                    res = f"{res} {sep.join(picked)}"
    safe_spaces = []
    for i, ch in enumerate(res):
        if ch != " ":
            continue
        prev_tok = res[:i].rsplit(None, 1)[-1] if res[:i].strip() else ""
        next_tok = res[i + 1:].split(None, 1)[0] if res[i + 1:].strip() else ""
        if not _SPECIAL_TOKEN_RE.match(prev_tok) and not _SPECIAL_TOKEN_RE.match(next_tok):
            safe_spaces.append(i)
    if safe_spaces:
        picks = sorted(random.sample(safe_spaces, min(len(safe_spaces), random.randint(1, 2))), reverse=True)
        for pos in picks:
            res = res[:pos] + random.choice(_INVISIBLE_CHARS) + res[pos:]
    elif res and not _SPECIAL_TOKEN_RE.match(res.split()[-1]):
        res = res + random.choice(_INVISIBLE_CHARS)
    return res.strip()


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    for path in (BASE_CONFIG_FILE, CONFIG_FILE):
        if path.exists():
            user = json.loads(path.read_text(encoding="utf-8"))
            for k, v in user.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
    if IS_LOW_RAM:
        cfg["headless"] = True
        cfg["max_parallel_contexts"] = 1
    env_par = (os.environ.get("FB_MAX_PARALLEL") or "").strip()
    if env_par:
        cfg["max_parallel_contexts"] = max(1, _safe_int(env_par, cfg["max_parallel_contexts"]))
    env_proxy = (os.environ.get("PROXY_URL") or "").strip()
    if env_proxy:
        cfg["proxy"] = env_proxy
    return cfg


def parse_proxy_config(cfg=None):
    raw = ((cfg or {}).get("proxy") or os.environ.get("PROXY_URL") or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw
    parts = urlsplit(raw)
    if not parts.hostname:
        return None
    port = f":{parts.port}" if parts.port else ""
    proxy = {"server": f"{parts.scheme}://{parts.hostname}{port}"}
    if parts.username is not None:
        proxy["username"] = unquote(parts.username)
    if parts.password is not None:
        proxy["password"] = unquote(parts.password)
    return proxy


def sync_from_cloud():
    return fb_storage.pull_all_files({
        "cookies.json": COOKIES_FILE,
        "profiles.json": PROFILES_FILE,
        "state.json": STATE_FILE,
        "config.json": CONFIG_FILE,
    })


def load_state():
    if STATE_FILE.exists():
        s = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if s.get("date") == str(date.today()):
            return s
    return {"date": str(date.today()), "counts": {}}


def save_state(s):
    with _STATE_LOCK:
        text = json.dumps(s, indent=2)
        _atomic_write_text(STATE_FILE, text)
        fb_storage.push_text("state.json", text)


def increment_state(state, action):
    with _STATE_LOCK:
        counts = state.setdefault("counts", {})
        counts[action] = counts.get(action, 0) + 1
        text = json.dumps(state, indent=2)
        _atomic_write_text(STATE_FILE, text)
        fb_storage.push_text("state.json", text)
        return counts[action]


def parse_cookies(path):
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        sys.exit("cookies.json is empty.")
    cookies = []
    if raw[0] in "[{":
        data = json.loads(raw)
        if isinstance(data, dict):
            data = data.get("cookies", [])
        same = {
            "no_restriction": "None",
            "none": "None",
            "lax": "Lax",
            "strict": "Strict",
            "unspecified": "Lax",
        }
        for c in data:
            if not isinstance(c, dict) or "name" not in c or "value" not in c:
                continue
            same_site = same.get(str(c.get("sameSite", "lax")).lower(), "Lax")
            item = {
                "name": str(c["name"]),
                "value": str(c["value"]),
                "domain": c.get("domain", ".facebook.com"),
                "path": c.get("path", "/"),
                "secure": True if same_site == "None" else bool(c.get("secure", True)),
                "httpOnly": bool(c.get("httpOnly", False)),
                "sameSite": same_site,
            }
            exp = c.get("expirationDate", c.get("expires"))
            if isinstance(exp, (int, float)) and exp > 0:
                item["expires"] = exp
            cookies.append(item)
    else:
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                cookies.append({
                    "name": k,
                    "value": v,
                    "domain": ".facebook.com",
                    "path": "/",
                    "secure": True,
                    "sameSite": "Lax",
                })
    if not any(c["name"] == "c_user" for c in cookies):
        log("Warning: no c_user cookie found; login may fail.")
    return cookies


def get_c_user(cookies):
    for c in cookies:
        if c["name"] == "c_user":
            return str(c["value"])
    return ""


def load_store(c_user):
    base = {
        "c_user": c_user,
        "profiles": {},
    }
    if not PROFILES_FILE.exists():
        return base
    try:
        data = json.loads(PROFILES_FILE.read_text(encoding="utf-8"))
        if data.get("c_user") == c_user and isinstance(data.get("profiles"), dict):
            base["profiles"] = data["profiles"]
    except Exception:
        pass
    return base


def save_store(store):
    with STORE_LOCK:
        clean = {
            "c_user": store.get("c_user", ""),
            "profiles": store.get("profiles", {}),
        }
        text = json.dumps(clean, indent=2, ensure_ascii=False)
        _atomic_write_text(PROFILES_FILE, text)
        fb_storage.push_text("profiles.json", text)


def set_profile_id(store, name, pid):
    with STORE_LOCK:
        key, _ = lookup_profile(store, name)
        store.setdefault("profiles", {})[key] = pid
        save_store(store)
        return key


def get_max_parallel_contexts(cfg=None):
    return max(1, _safe_int((cfg or {}).get("max_parallel_contexts", 2), 2))


def lookup_profile(store, name):
    profiles = store.get("profiles", {})
    if name in profiles:
        return name, profiles[name]
    low = name.lower()
    for k, v in profiles.items():
        if k.lower() == low:
            return k, v
    return name, None


def setup_env(args):
    cfg = load_config()
    fast = bool(args.fast or cfg.get("fast") or args.action == "serve")
    if fast:
        cfg["headless"] = True
        cfg["delay_min"], cfg["delay_max"] = 3, 7
        cfg["typing_delay_ms"] = [30, 75]
        cfg["profile_delay"] = [1.5, 3.5]
        cfg["comment_delay"] = [6, 12]
        cfg["join_delay"] = [4, 8]
        cfg["post_delay"] = [8, 15]
    if not COOKIES_FILE.exists():
        sys.exit("cookies.json not found. See cookies.example.json.")
    if getattr(args, "show", False) and not IS_HEROKU:
        cfg["headless"] = False
    if getattr(args, "no_anti_spam", False):
        cfg["anti_spam"] = False
    return cfg, parse_cookies(COOKIES_FILE), fast