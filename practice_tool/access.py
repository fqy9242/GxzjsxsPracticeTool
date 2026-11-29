"""One-time administrator setup and persistent login sessions."""

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import deque
from contextlib import closing, contextmanager
from http import HTTPStatus
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit


SESSION_COOKIE = "practice_session"
SESSION_SECONDS = 12 * 60 * 60
_ITERATIONS = 600_000
_USERNAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


class AccessError(ValueError):
    def __init__(self, message: str, status: HTTPStatus = HTTPStatus.BAD_REQUEST):
        super().__init__(message)
        self.status = status


def _hash_password(password: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)


def _token_digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


class ServerAccess:
    def __init__(self, directory: Path, server_mode: bool):
        self.server_mode = server_mode
        self.origin = os.environ.get("PRACTICE_PUBLIC_ORIGIN", "").rstrip("/") if server_mode else ""
        if self.origin:
            try:
                parsed = urlsplit(self.origin)
                port = parsed.port
            except ValueError:
                raise AccessError("PRACTICE_PUBLIC_ORIGIN 的地址或端口无效。") from None
            if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
                    or parsed.path or parsed.query or parsed.fragment):
                raise AccessError("PRACTICE_PUBLIC_ORIGIN 必须为完整站点源，例如 https://practice.example.com。")
            self.host = parsed.netloc.lower()
            if port == {"http": 80, "https": 443}[parsed.scheme]:
                self.host = self.host.rsplit(":", 1)[0]
            self.origin = f"{parsed.scheme}://{self.host}"

        token = os.environ.get("PRACTICE_SETUP_TOKEN", "") if server_mode else ""
        self._setup_digest = _token_digest(token) if len(token) >= 32 else None
        self._login_lock = threading.Lock()
        self._login_failures = deque()
        self._db_path = directory / "practice.sqlite3"
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS administrator (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    username TEXT NOT NULL,
                    salt BLOB NOT NULL,
                    password_hash BLOB NOT NULL,
                    iterations INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS admin_sessions (
                    token_hash BLOB PRIMARY KEY,
                    expires_at INTEGER NOT NULL
                );
            """)

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self._db_path, timeout=5)) as db, db:
            yield db

    def initialized(self) -> bool:
        with self._db() as db:
            return db.execute("SELECT 1 FROM administrator WHERE id = 1").fetchone() is not None

    def initialize(self, username, password, token, *, local_request: bool) -> None:
        if self.initialized():
            raise AccessError("管理员已设置，请登录。", HTTPStatus.CONFLICT)
        if self.server_mode:
            if (self._setup_digest is None or not isinstance(token, str)
                    or not hmac.compare_digest(_token_digest(token), self._setup_digest)):
                raise AccessError("初始化密钥无效或尚未配置。", HTTPStatus.FORBIDDEN)
        elif not local_request:
            raise AccessError("请在运行 PracticeTool 的设备上设置管理员。", HTTPStatus.FORBIDDEN)
        if not isinstance(username, str) or not _USERNAME.fullmatch(username):
            raise AccessError("用户名须为 1 至 64 位英文字母、数字、点、下划线或连字符。")
        if not isinstance(password, str) or not 12 <= len(password) <= 128:
            raise AccessError("密码须为 12 至 128 个字符。")
        salt = secrets.token_bytes(16)
        password_hash = _hash_password(password, salt, _ITERATIONS)
        with self._db() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO administrator VALUES (1, ?, ?, ?, ?)",
                (username, salt, password_hash, _ITERATIONS),
            )
            if not inserted.rowcount:
                raise AccessError("管理员已设置，请登录。", HTTPStatus.CONFLICT)

    def login(self, username, password) -> str:
        if not isinstance(username, str) or not isinstance(password, str) or not 1 <= len(password) <= 128:
            raise AccessError("请输入管理员用户名和密码。")
        if not self._login_lock.acquire(blocking=False):
            raise AccessError("正在验证登录，请稍后重试。", HTTPStatus.TOO_MANY_REQUESTS)
        try:
            now = int(time.time())
            while self._login_failures and self._login_failures[0] <= now - 60:
                self._login_failures.popleft()
            if len(self._login_failures) >= 10:
                raise AccessError("登录尝试过多，请稍后重试。", HTTPStatus.TOO_MANY_REQUESTS)
            with self._db() as db:
                admin = db.execute("SELECT username, salt, password_hash, iterations FROM administrator").fetchone()
                if admin is None:
                    raise AccessError("请先设置管理员。", HTTPStatus.CONFLICT)
                expected_user, salt, digest, iterations = admin
                password_ok = hmac.compare_digest(_hash_password(password, salt, iterations), digest)
                username_ok = hmac.compare_digest(username.encode("utf-8"), expected_user.encode("utf-8"))
                if not (password_ok and username_ok):
                    self._login_failures.append(now)
                    raise AccessError("用户名或密码错误。", HTTPStatus.UNAUTHORIZED)
                self._login_failures.clear()
                token = secrets.token_urlsafe(32)
                db.execute("DELETE FROM admin_sessions WHERE expires_at <= ?", (now,))
                db.execute("INSERT INTO admin_sessions VALUES (?, ?)", (_token_digest(token), now + SESSION_SECONDS))
                return token
        finally:
            self._login_lock.release()

    def accepts(self, token: Optional[str]) -> bool:
        if not token or not _TOKEN.fullmatch(token):
            return False
        with self._db() as db:
            return db.execute(
                "SELECT 1 FROM admin_sessions WHERE token_hash = ? AND expires_at > ?",
                (_token_digest(token), int(time.time())),
            ).fetchone() is not None

    def logout(self, token: Optional[str]) -> None:
        if token and _TOKEN.fullmatch(token):
            with self._db() as db:
                db.execute("DELETE FROM admin_sessions WHERE token_hash = ?", (_token_digest(token),))
