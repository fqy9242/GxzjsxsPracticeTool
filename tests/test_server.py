from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from practice_tool.access import AccessError, ServerAccess, SESSION_COOKIE
from practice_tool.secrets import SecretError, SecretStore
from practice_tool.web import WebError, open_web_server


@unittest.skipIf(sys.platform == "win32", "Linux credential format")
class PortableCredentialTests(unittest.TestCase):
    def test_ciphertext_and_key_persist_across_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = SecretStore(root)
            token = first.seal(b"private-password")
            self.assertNotIn(b"private-password", token)
            self.assertEqual(SecretStore(root).unseal(token), b"private-password")
            self.assertEqual((root / "secret.key").stat().st_mode & 0o777, 0o600)

    def test_tampered_tokens_wrong_keys_and_windows_credentials_are_rejected(self):
        with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as two:
            store = SecretStore(Path(one))
            token = store.seal(b"private")
            for value in (token[:-5] + b"12345", b"DPAPI bytes"):
                with self.subTest(value=value), self.assertRaises(SecretError):
                    store.unseal(value)
            with self.assertRaisesRegex(SecretError, "secret.key"):
                SecretStore(Path(two)).unseal(token)

    def test_windows_still_uses_existing_dpapi_functions(self):
        with tempfile.TemporaryDirectory() as directory, patch("practice_tool.secrets.sys.platform", "win32"):
            with patch("practice_tool.secrets._crypt", return_value=b"DPAPI") as crypt:
                store = SecretStore(Path(directory))
                self.assertEqual(store.seal(b"password"), b"DPAPI")
                crypt.assert_called_once_with(b"password", protect=True)
                store.unseal(b"existing-windows-credential")
                crypt.assert_called_with(b"existing-windows-credential", protect=False)
            self.assertFalse((Path(directory) / "secret.key").exists())


class ServerTests(unittest.TestCase):
    password = "test-admin-password-123"
    setup_token = "test-setup-token-0123456789abcdef"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        patcher = patch.dict(os.environ, {"PRACTICE_SETUP_TOKEN": self.setup_token, "PRACTICE_PUBLIC_ORIGIN": ""})
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("practice_tool.client.PracticeClient._post", side_effect=AssertionError("Offline test"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.context = open_web_server("127.0.0.1", 0, data_dir=self.directory, server_mode=True)
        self.server = self.context.__enter__()
        self.addCleanup(self.context.__exit__, None, None, None)
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 5)
        self.addCleanup(self.server.shutdown)
        self.cookie = None

    def request(self, path="/api/dashboard", *, method="GET", payload=None, credentials=True, origin=None, host=None, extra=None):
        headers = {}
        if credentials and self.cookie:
            headers["Cookie"] = self.cookie
        if origin:
            headers["Origin"] = origin
        if host:
            headers["Host"] = host
        if extra:
            headers.update(extra)
        body = json.dumps(payload) if payload is not None else None
        if body:
            headers["Content-Type"] = "application/json"
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def post(self, path, payload, **options):
        options.setdefault("origin", f"http://127.0.0.1:{self.server.server_port}")
        return self.request(path, method="POST", payload=payload, **options)

    def initialize(self, **overrides):
        payload = {"username": "admin", "password": self.password, "token": self.setup_token}
        return self.post("/api/auth/setup", {**payload, **overrides})

    def login(self):
        status, headers, body = self.post("/api/auth/login", {"username": "admin", "password": self.password})
        self.assertEqual(status, 200, body)
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        return headers

    def test_health_is_available_but_pages_and_apis_require_login(self):
        self.assertEqual(self.request("/healthz", credentials=False)[0], 200)
        for route in ("/", "/schedule"):
            status, headers, _ = self.request(route)
            self.assertEqual((status, headers["Location"]), (303, "/setup"))
        for route in ("/dashboard.js", "/api/dashboard", "/api/mail-settings"):
            with self.subTest(route=route):
                self.assertEqual(self.request(route)[0], 401)
        self.assertEqual(self.post("/api/accounts/delete", {"id": 1})[0], 401)
        self.assertEqual(self.post("/api/status", {})[0], 401)

    def test_setup_requires_token_and_locks_after_restart(self):
        status, _, page = self.request("/setup")
        self.assertEqual(status, 200)
        self.assertIn(b'name="token" required', page)
        self.assertEqual(self.initialize(token="wrong")[0], 403)
        self.assertEqual(self.initialize(password="short")[0], 400)
        self.assertEqual(self.initialize()[0], 201)
        self.assertEqual(self.request("/setup")[1]["Location"], "/login")
        self.assertEqual(self.initialize(username="another")[0], 409)
        self.server.access = ServerAccess(self.directory, True)
        self.assertEqual(self.initialize(username="another")[0], 409)
        with sqlite3.connect(self.directory / "practice.sqlite3") as db:
            username, salt, digest = db.execute("SELECT username, salt, password_hash FROM administrator").fetchone()
        self.assertEqual(username, "admin")
        self.assertEqual(len(salt), 16)
        self.assertNotEqual(digest, self.password.encode())
        self.login()

    def test_two_concurrent_setup_attempts_can_create_only_one_administrator(self):
        def create(username):
            try:
                self.server.access.initialize(username, self.password, self.setup_token, local_request=False)
                return 201
            except AccessError as error:
                return error.status
        with ThreadPoolExecutor(max_workers=2) as tasks:
            self.assertEqual(sorted(tasks.map(create, ("first", "second"))), [201, 409])

    def test_valid_credentials_open_dashboard_from_remote_host(self):
        self.assertEqual(self.initialize()[0], 201)
        self.login()
        status, _, body = self.request("/", host="server.example:8765")
        self.assertEqual(status, 200)
        self.assertIn(b'account-form', body)
        status, _, body = self.request(host="server.example:8765")
        self.assertEqual(status, 200)
        self.assertIn("holidays", json.loads(body)["schedule_modes"])

    def test_invalid_credentials_do_not_expose_data(self):
        self.assertEqual(self.initialize()[0], 201)
        self.assertEqual(self.post("/api/auth/login", {"username": "admin", "password": "wrong"})[0], 401)
        self.assertEqual(self.request(extra={"Cookie": f"{SESSION_COOKIE}=invalid"})[0], 401)

    def test_logout_and_expiration_invalidate_session(self):
        self.assertEqual(self.initialize()[0], 201)
        self.login()
        self.assertEqual(self.post("/api/auth/logout", {})[0], 200)
        self.assertEqual(self.request()[0], 401)
        self.login()
        with sqlite3.connect(self.directory / "practice.sqlite3") as db:
            db.execute("UPDATE admin_sessions SET expires_at = 0")
        self.assertEqual(self.request()[0], 401)

    def test_same_origin_account_save_encryption_and_restart(self):
        self.assertEqual(self.initialize()[0], 201)
        self.login()
        payload = {"name": "Integration", "username": "student", "password": "student-password",
                   "enabled": False, "schedule_mode": "holidays", "time_mode": "random",
                   "check_time": "09:00", "check_time_end": "10:00",
                   "check_location": {"latitude": 22.817, "longitude": 108.366, "radius": 100}}
        host = "server.example:8765"
        status, _, body = self.request("/api/accounts", method="POST", payload=payload, host=host,
                                       origin="http://" + host)
        self.assertEqual(status, 200, body)
        details = json.loads(self.request()[2])["accounts"][0]
        self.assertEqual(details["schedule_mode"], "holidays")
        self.assertEqual(details["time_mode"], "random")
        self.assertNotIn("password", details)
        with sqlite3.connect(self.directory / "practice.sqlite3") as db:
            encrypted = db.execute("SELECT password FROM accounts").fetchone()[0]
        self.assertNotIn(b"student-password", encrypted)
        self.assertEqual(SecretStore(self.directory).unseal(encrypted), b"student-password")

    def test_authenticated_cross_origin_or_missing_origin_posts_are_rejected(self):
        self.assertEqual(self.initialize()[0], 201)
        self.login()
        for origin in ("https://attacker.example", None):
            with self.subTest(origin=origin):
                status, _, _ = self.request("/api/accounts/delete", method="POST", payload={"id": 1}, origin=origin)
                self.assertEqual(status, 403)
        self.assertEqual(self.request(extra={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.post("/api/auth/logout", {}, origin="https://attacker.example")[0], 403)

    def test_server_cannot_initialize_without_setup_token_and_desktop_stays_local(self):
        with patch.dict(os.environ, {"PRACTICE_SETUP_TOKEN": ""}):
            self.server.access = ServerAccess(self.directory, True)
            self.assertEqual(self.initialize()[0], 403)
        with self.assertRaisesRegex(WebError, "HTTPS"):
            with open_web_server("0.0.0.0", 0, data_dir=self.directory):
                pass
        self.server.access = ServerAccess(self.directory, False)
        self.assertEqual(self.request("/")[1]["Location"], "/setup")
        self.assertEqual(self.initialize(token="")[0], 201)
        self.assertEqual(self.request("/")[1]["Location"], "/login")

    def test_proxy_origin_is_explicit_and_forwarded_headers_are_not_trusted(self):
        self.assertEqual(self.initialize()[0], 201)
        self.login()
        self.server.access.origin = "https://practice.example"
        self.server.access.host = "practice.example"
        self.assertEqual(self.request(host="practice.example", origin="https://practice.example")[0], 200)
        self.assertEqual(self.request(host="practice.example", origin="https://attacker.example",
                                      extra={"X-Forwarded-Host": "attacker.example"})[0], 403)
        self.assertEqual(self.request(host="attacker.example")[0], 403)
        status, headers, _ = self.post("/api/auth/login", {"username": "admin", "password": self.password},
                                        host="practice.example", origin="https://practice.example")
        self.assertEqual(status, 200)
        self.assertIn("; Secure", headers["Set-Cookie"])


@unittest.skipIf(sys.platform == "win32", "Linux service lifecycle")
class LifecycleTests(unittest.TestCase):
    origin = "https://practice.example"

    @contextmanager
    def running_server(self, directory, token):
        env = {**os.environ, "PRACTICE_SETUP_TOKEN": token, "PRACTICE_PUBLIC_ORIGIN": self.origin}
        process = subprocess.Popen([sys.executable, "-m", "practice_tool", "web", "--server", "--port", "0",
                                    "--data-dir", directory], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   encoding="utf-8", env=env)
        try:
            started = process.stdout.readline()
            self.assertIn("PracticeTool 已监听", started)
            yield urlsplit(started.split()[-1]).port
            process.terminate()
            _, stderr = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, stderr)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()

    def request(self, port, path, *, payload=None, cookie=None):
        headers = {"Host": urlsplit(self.origin).netloc}
        if cookie:
            headers["Cookie"] = cookie
        if payload is not None:
            headers.update({"Origin": self.origin, "Content-Type": "application/json"})
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request("GET" if payload is None else "POST", path,
                               body=None if payload is None else json.dumps(payload), headers=headers)
            response = connection.getresponse()
            response.read()
            return response.status, dict(response.getheaders())
        finally:
            connection.close()

    def test_sigterm_stops_server_cleanly_and_retains_data(self):
        with tempfile.TemporaryDirectory() as directory:
            token = ServerTests.setup_token
            credentials = {"username": "admin", "password": ServerTests.password}
            setup = {**credentials, "token": token}
            with self.running_server(directory, token) as port:
                self.assertEqual(self.request(port, "/api/auth/setup", payload=setup)[0], 201)
                status, headers = self.request(port, "/api/auth/login", payload=credentials)
                self.assertEqual(status, 200)
                self.assertIn("; Secure", headers["Set-Cookie"])
                cookie = headers["Set-Cookie"].split(";", 1)[0]
            self.assertTrue((Path(directory) / "secret.key").exists())
            with sqlite3.connect(Path(directory) / "practice.sqlite3") as db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            with self.running_server(directory, "") as port:
                status, headers = self.request(port, "/setup")
                self.assertEqual((status, headers["Location"]), (303, "/login"))
                self.assertEqual(self.request(port, "/api/auth/setup", payload=setup)[0], 409)
                self.assertEqual(self.request(port, "/api/dashboard")[0], 401)
                self.assertEqual(self.request(port, "/api/dashboard", cookie=cookie)[0], 200)


if __name__ == "__main__":
    unittest.main()
