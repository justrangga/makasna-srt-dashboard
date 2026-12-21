"""Small, dependency-free security state helpers for the Makasna dashboard."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import time
from typing import Tuple

LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_FAILURES = 5
LOGIN_BLOCK_SECONDS = 15 * 60


MEDIA_ACTIONS = frozenset({"publish", "read"})

def normalize_media_actions(actions):
    """Return a canonical media action list or raise ValueError."""
    if not isinstance(actions, (list, tuple, set)):
        raise ValueError("Media actions must be a list")
    normalized = sorted({str(action).strip().lower() for action in actions})
    if not normalized or any(action not in MEDIA_ACTIONS for action in normalized):
        raise ValueError("Actions must contain publish and/or read")
    return normalized


def _connect(db_path: str) -> sqlite3.Connection:
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10, isolation_level=None)
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA synchronous = FULL")
    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass
    return conn


def initialize_security_db(db_path: str) -> None:
    conn = _connect(db_path)
    try:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS login_attempts (
                identity_key TEXT PRIMARY KEY,
                window_started REAL NOT NULL,
                failures INTEGER NOT NULL,
                blocked_until REAL NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL
            )"""
        )
    finally:
        if conn is not None:
            conn.close()
    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass


def _identity_key(remote_addr: str, username: str) -> str:
    material = f"{remote_addr or 'unknown'}\0{(username or '').casefold()}".encode("utf-8", "replace")
    return hashlib.sha256(material).hexdigest()


def login_allowed(db_path: str, remote_addr: str, username: str, now: float | None = None) -> Tuple[bool, int]:
    """Return (allowed, retry_after_seconds) for an IP+username pair."""
    now = time.time() if now is None else float(now)
    key = _identity_key(remote_addr, username)
    conn = None
    try:
        initialize_security_db(db_path)
        conn = _connect(db_path)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT window_started, failures, blocked_until FROM login_attempts WHERE identity_key = ?",
            (key,),
        ).fetchone()
        if not row:
            conn.execute("COMMIT")
            return True, 0
        window_started, failures, blocked_until = row
        if blocked_until > now:
            conn.execute("COMMIT")
            return False, max(1, int(blocked_until - now + 0.999))
        if now - window_started >= LOGIN_WINDOW_SECONDS:
            conn.execute("DELETE FROM login_attempts WHERE identity_key = ?", (key,))
        conn.execute("COMMIT")
        return True, 0
    except Exception:
        try:
            if conn is not None:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        # Fail closed if rate-limit state cannot be read reliably.
        return False, LOGIN_BLOCK_SECONDS
    finally:
        if conn is not None:
            conn.close()


def record_login_failure(db_path: str, remote_addr: str, username: str, now: float | None = None) -> Tuple[int, int]:
    """Record a failed attempt; return (failure_count, retry_after_seconds)."""
    now = time.time() if now is None else float(now)
    key = _identity_key(remote_addr, username)
    conn = None
    try:
        initialize_security_db(db_path)
        conn = _connect(db_path)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT window_started, failures FROM login_attempts WHERE identity_key = ?",
            (key,),
        ).fetchone()
        if not row or now - row[0] >= LOGIN_WINDOW_SECONDS:
            window_started, failures = now, 0
        else:
            window_started, failures = row[0], int(row[1])
        failures += 1
        blocked_until = now + LOGIN_BLOCK_SECONDS if failures >= LOGIN_MAX_FAILURES else 0
        conn.execute(
            """INSERT INTO login_attempts(identity_key, window_started, failures, blocked_until, updated_at)
               VALUES(?, ?, ?, ?, ?)
               ON CONFLICT(identity_key) DO UPDATE SET
                 window_started=excluded.window_started,
                 failures=excluded.failures,
                 blocked_until=excluded.blocked_until,
                 updated_at=excluded.updated_at""",
            (key, window_started, failures, blocked_until, now),
        )
        conn.execute("DELETE FROM login_attempts WHERE updated_at < ?", (now - 86400,))
        conn.execute("COMMIT")
        return failures, max(0, int(blocked_until - now + 0.999))
    except Exception:
        try:
            if conn is not None:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        # Caller should treat DB failure as throttled.
        return LOGIN_MAX_FAILURES, LOGIN_BLOCK_SECONDS
    finally:
        if conn is not None:
            conn.close()


def clear_login_failures(db_path: str, remote_addr: str, username: str) -> None:
    key = _identity_key(remote_addr, username)
    conn = None
    try:
        initialize_security_db(db_path)
        conn = _connect(db_path)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM login_attempts WHERE identity_key = ?", (key,))
        conn.execute("COMMIT")
    except Exception:
        try:
            if conn is not None:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
    finally:
        if conn is not None:
            conn.close()


RESOURCE_WINDOW_SECONDS = 60
RESOURCE_MAX_AUTH_ATTEMPTS = 30
RESOURCE_BLOCK_SECONDS = 300

def initialize_resource_db(db_path: str) -> None:
    conn = _connect(db_path)
    try:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS media_auth_attempts (
                identity_key TEXT PRIMARY KEY,
                window_started REAL NOT NULL,
                attempts INTEGER NOT NULL,
                blocked_until REAL NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL
            )"""
        )
    finally:
        conn.close()
    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass

def _resource_key(identity: str) -> str:
    return hashlib.sha256(str(identity or "unknown").encode("utf-8", "replace")).hexdigest()

def media_auth_allowed(db_path: str, identity: str, now: float | None = None) -> Tuple[bool, int]:
    now = time.time() if now is None else float(now)
    key = _resource_key(identity)
    conn = None
    try:
        initialize_resource_db(db_path)
        conn = _connect(db_path)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT window_started, attempts, blocked_until FROM media_auth_attempts WHERE identity_key = ?",
            (key,),
        ).fetchone()
        if not row:
            conn.execute("COMMIT")
            return True, 0
        window_started, attempts, blocked_until = row
        if blocked_until > now:
            conn.execute("COMMIT")
            return False, max(1, int(blocked_until - now + 0.999))
        if now - window_started >= RESOURCE_WINDOW_SECONDS:
            conn.execute("DELETE FROM media_auth_attempts WHERE identity_key = ?", (key,))
        conn.execute("COMMIT")
        return True, 0
    except Exception:
        try:
            if conn is not None:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return False, RESOURCE_BLOCK_SECONDS
    finally:
        if conn is not None:
            conn.close()

def record_media_auth_failure(db_path: str, identity: str, now: float | None = None) -> Tuple[int, int]:
    now = time.time() if now is None else float(now)
    key = _resource_key(identity)
    conn = None
    try:
        initialize_resource_db(db_path)
        conn = _connect(db_path)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT window_started, attempts FROM media_auth_attempts WHERE identity_key = ?",
            (key,),
        ).fetchone()
        if not row or now - row[0] >= RESOURCE_WINDOW_SECONDS:
            window_started, attempts = now, 0
        else:
            window_started, attempts = row[0], int(row[1])
        attempts += 1
        blocked_until = now + RESOURCE_BLOCK_SECONDS if attempts >= RESOURCE_MAX_AUTH_ATTEMPTS else 0
        conn.execute(
            """INSERT INTO media_auth_attempts(identity_key, window_started, attempts, blocked_until, updated_at)
               VALUES(?, ?, ?, ?, ?)
               ON CONFLICT(identity_key) DO UPDATE SET
                 window_started=excluded.window_started, attempts=excluded.attempts,
                 blocked_until=excluded.blocked_until, updated_at=excluded.updated_at""",
            (key, window_started, attempts, blocked_until, now),
        )
        conn.execute("DELETE FROM media_auth_attempts WHERE updated_at < ?", (now - 86400,))
        conn.execute("COMMIT")
        return attempts, max(0, int(blocked_until - now + 0.999))
    except Exception:
        try:
            if conn is not None:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return RESOURCE_MAX_AUTH_ATTEMPTS, RESOURCE_BLOCK_SECONDS
    finally:
        if conn is not None:
            conn.close()

def clear_media_auth_failures(db_path: str, identity: str) -> None:
    conn = None
    try:
        initialize_resource_db(db_path)
        conn = _connect(db_path)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM media_auth_attempts WHERE identity_key = ?", (_resource_key(identity),))
        conn.execute("COMMIT")
    except Exception:
        try:
            if conn is not None:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
    finally:
        if conn is not None:
            conn.close()



def inspect_sqlite_database(db_path: str) -> dict:
    """Return a bounded integrity/status report without exposing database contents."""
    result = {"ok": False, "exists": os.path.isfile(db_path), "integrity": "unavailable", "journal_mode": None, "size_bytes": 0}
    if not result["exists"]:
        return result
    try:
        result["size_bytes"] = os.path.getsize(db_path)
        conn = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("PRAGMA quick_check(1)").fetchone()
            result["integrity"] = str(row[0]) if row else "no_result"
            mode = conn.execute("PRAGMA journal_mode").fetchone()
            result["journal_mode"] = str(mode[0]).lower() if mode else None
            result["ok"] = result["integrity"] == "ok"
        finally:
            conn.close()
    except (OSError, sqlite3.Error, ValueError):
        result["integrity"] = "error"
    return result


def checkpoint_sqlite_database(db_path: str) -> bool:
    """Checkpoint a WAL database; return False on any SQLite failure."""
    if not os.path.isfile(db_path):
        return False
    conn = None
    try:
        conn = sqlite3.connect(db_path, timeout=10, isolation_level=None)
        conn.execute("PRAGMA busy_timeout = 10000")
        row = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        return bool(row is not None and int(row[0]) == 0)
    except sqlite3.Error:
        return False
    finally:
        if conn is not None:
            conn.close()


def backup_sqlite_database(db_path: str, destination: str) -> dict:
    """Create a consistent SQLite backup via the online backup API and atomic rename."""
    import tempfile

    source = os.path.abspath(db_path)
    target = os.path.abspath(destination)
    if not os.path.isfile(source):
        raise FileNotFoundError(source)
    if source == target:
        raise ValueError("Backup destination must differ from the live database")
    parent = os.path.dirname(target)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".sqlite-backup-", suffix=".tmp", dir=parent)
    os.close(fd)
    try:
        src = sqlite3.connect(source, timeout=10)
        dst = sqlite3.connect(temporary, timeout=10)
        try:
            src.backup(dst)
            check = dst.execute("PRAGMA integrity_check").fetchone()
            if not check or check[0] != "ok":
                raise sqlite3.DatabaseError("SQLite backup integrity check failed")
            dst.commit()
        finally:
            dst.close()
            src.close()
        os.chmod(temporary, 0o600)
        with open(temporary, "rb") as handle:
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        dir_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        return {"path": target, "size_bytes": os.path.getsize(target), "integrity": "ok"}
    finally:
        try:
            if os.path.exists(temporary):
                os.unlink(temporary)
        except OSError:
            pass

def atomic_write_json(path: str, data, mode: int = 0o600) -> None:
    """Durably replace a JSON state file without predictable temporary names."""
    import json
    import tempfile

    target = os.path.abspath(path)
    parent = os.path.dirname(target)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".makasna-state-", suffix=".tmp", dir=parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = None
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        dir_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if os.path.exists(temporary):
                os.unlink(temporary)
        except OSError:
            pass


def safe_tail_file(path: str, *, max_bytes: int = 1024 * 1024, max_lines: int = 1000):
    """Read a bounded tail from a regular file, refusing symlinks."""
    import stat

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Log target is not a standalone regular file")
        start = max(0, info.st_size - max_bytes)
        os.lseek(fd, start, os.SEEK_SET)
        chunks = []
        remaining = max_bytes
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks).decode("utf-8", "replace")
        lines = raw.splitlines()
        return lines[-max_lines:], info.st_size
    finally:
        os.close(fd)
