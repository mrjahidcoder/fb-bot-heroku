"""Optional encrypted Heroku PostgreSQL persistence for FB Studio.

When DATABASE_URL is unset (normal local usage), all functions are safe no-ops.
When DATABASE_URL is set (Heroku), cookies, cached Pages, daily state, and config
are encrypted with Fernet (using SESSION_SECRET) and synced to PostgreSQL so they
survive dyno restarts and redeploys.
"""
import base64
import hashlib
import os
import threading
from pathlib import Path

try:
    import psycopg
except ImportError:
    psycopg = None

try:
    from cryptography.fernet import Fernet, InvalidToken
except ImportError:
    Fernet = None
    InvalidToken = Exception

_SYNC_LOCK = threading.RLock()
_TABLE_READY = False
_ENC_PREFIX = "enc:v1:"


def _db_url():
    raw = (os.environ.get("DATABASE_URL") or "").strip()
    if raw.startswith("postgres://"):
        raw = "postgresql://" + raw[len("postgres://"):]
    return raw


def is_enabled():
    return bool(_db_url() and psycopg is not None)


def _get_fernet():
    if Fernet is None:
        return None
    secret = (os.environ.get("SESSION_SECRET") or os.environ.get("LOGIN_PASSWORD") or "").strip()
    if not secret:
        return None
    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode("utf-8")).digest())
    return Fernet(key)


def _encrypt(text):
    f = _get_fernet()
    if f is None:
        return text
    return _ENC_PREFIX + f.encrypt(text.encode("utf-8")).decode("ascii")


def _decrypt(blob):
    if not isinstance(blob, str):
        return None
    if not blob.startswith(_ENC_PREFIX):
        return blob
    f = _get_fernet()
    if f is None:
        return None
    token = blob[len(_ENC_PREFIX):].encode("ascii")
    try:
        return f.decrypt(token).decode("utf-8")
    except InvalidToken:
        return None


def storage_status():
    enabled = is_enabled()
    return {
        "enabled": enabled,
        "backend": "postgres" if enabled else "local",
        "encrypted": bool(enabled and _get_fernet() is not None),
    }


def _connect():
    url = _db_url()
    if not url or psycopg is None:
        return None
    return psycopg.connect(url, autocommit=True, connect_timeout=10)


def _ensure_table(conn):
    global _TABLE_READY
    if _TABLE_READY:
        return
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS fb_studio_kv (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
    _TABLE_READY = True


def push_text(key, text):
    if not is_enabled():
        return False
    payload = _encrypt(text)
    with _SYNC_LOCK:
        try:
            with _connect() as conn:
                if conn is None:
                    return False
                _ensure_table(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO fb_studio_kv (k, v, updated_at)
                        VALUES (%s, %s, NOW())
                        ON CONFLICT (k) DO UPDATE
                        SET v = EXCLUDED.v, updated_at = NOW()
                        """,
                        (key, payload),
                    )
            return True
        except Exception as e:
            print(f"[storage] Warning: could not push '{key}' to Postgres: {e}", flush=True)
            return False


def pull_text(key):
    if not is_enabled():
        return None
    with _SYNC_LOCK:
        try:
            with _connect() as conn:
                if conn is None:
                    return None
                _ensure_table(conn)
                with conn.cursor() as cur:
                    cur.execute("SELECT v FROM fb_studio_kv WHERE k = %s", (key,))
                    row = cur.fetchone()
                if not row:
                    return None
                return _decrypt(row[0])
        except Exception as e:
            print(f"[storage] Warning: could not pull '{key}' from Postgres: {e}", flush=True)
            return None


def push_file(key, path):
    p = Path(path)
    if not is_enabled() or not p.is_file():
        return False
    try:
        return push_text(key, p.read_text(encoding="utf-8"))
    except OSError:
        return False


def pull_all_files(file_map):
    """Restore {key: Path} from Postgres on startup (does not fail if DB is empty)."""
    if not is_enabled():
        return {}
    restored = {}
    with _SYNC_LOCK:
        try:
            with _connect() as conn:
                if conn is None:
                    return {}
                _ensure_table(conn)
                with conn.cursor() as cur:
                    cur.execute("SELECT k, v FROM fb_studio_kv")
                    rows = dict(cur.fetchall())
            for key, path in file_map.items():
                blob = rows.get(key)
                if not blob:
                    continue
                plain = _decrypt(blob)
                if plain is None:
                    print(f"[storage] Warning: failed to decrypt '{key}' (check SESSION_SECRET)", flush=True)
                    continue
                p = Path(path)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(plain, encoding="utf-8")
                restored[key] = True
        except Exception as e:
            print(f"[storage] Warning: startup Postgres pull failed: {e}", flush=True)
    return restored
