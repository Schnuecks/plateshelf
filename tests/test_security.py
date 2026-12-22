"""Security headers, event log, passkeys (with an emulated device) and PASSWORD_LOGIN=off."""
import base64
import hashlib
import json
import secrets
import struct

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from app import auth, passkeys, store

ORIGIN = "http://testserver"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class Authenticator:
    """A passkey: generates keys and signs like a real device."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = secrets.token_bytes(16)
        self.count = 0

    def _client(self, kind, challenge, origin):
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin}).encode()

    def create(self, options, origin=ORIGIN):
        nums = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: nums.x.to_bytes(32, "big"), -3: nums.y.to_bytes(32, "big")})
        data = (hashlib.sha256(options["rp"]["id"].encode()).digest() + bytes([0x45]) + struct.pack(">I", 0)
                + bytes(16) + struct.pack(">H", len(self.cred_id)) + self.cred_id + cose)
        att = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": data})
        return {"id": b64(self.cred_id), "rawId": b64(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64(self._client("webauthn.create", options["challenge"], origin)),
                             "attestationObject": b64(att)}, "clientExtensionResults": {}}

    def get(self, options, origin=ORIGIN, verified=True):
        self.count += 1
        client = self._client("webauthn.get", options["challenge"], origin)
        data = hashlib.sha256(options["rpId"].encode()).digest() + bytes([0x05 if verified else 0x01]) \
            + struct.pack(">I", self.count)
        sig = self.key.sign(data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": b64(self.cred_id), "rawId": b64(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64(client), "authenticatorData": b64(data), "signature": b64(sig)},
                "clientExtensionResults": {}}


@pytest.fixture
def client(lib, monkeypatch):
    from app import main
    monkeypatch.setenv("AUTH", "on")
    monkeypatch.setenv("SCAN_INTERVAL", "3600")
    for name in ("AUTH_USER", "AUTH_PASSWORD", "AUTH_PASSWORD_HASH", "PASSWORD_LOGIN", "OIDC_ISSUER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(auth, "_failures", {})
    monkeypatch.setattr(auth, "_basic_ok", {})
    monkeypatch.setattr(passkeys, "_challenges", {})
    with TestClient(main.app) as c:
        auth.create_user("andreas", "andreas-pass-123", "admin")
        yield c


def login(c, name="andreas", password="andreas-pass-123"):
    return c.post("/login", data={"user": name, "password": password}, follow_redirects=False)


def add_passkey(c, name="Handy"):
    key = Authenticator()
    opts = c.post("/account/passkeys/options").json()
    assert opts["options"]["rp"]["id"] == "testserver"
    r = c.post("/account/passkeys", json={"token": opts["token"], "name": name,
                                          "credential": key.create(opts["options"])})
    return key, r


def passkey_login(c, key, **kwargs):
    opts = c.post("/login/passkey/options").json()
    assert opts["options"]["userVerification"] == "required"
    return c.post("/login/passkey", json={"token": opts["token"], "next": "/history",
                                          "credential": key.get(opts["options"], **kwargs)})


def test_security_headers_everywhere(client):
    for path in ("/login", "/static/style.css", "/healthz"):
        r = client.get(path)
        assert "default-src 'self'" in r.headers["content-security-policy"], path
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
        assert r.headers["x-frame-options"] == "DENY" and r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "same-origin"
        assert r.headers["cross-origin-resource-policy"] == "same-origin"
        assert r.headers["cross-origin-embedder-policy"] == "require-corp"
    csp = client.get("/login").headers["content-security-policy"]
    assert "'unsafe-inline'" not in csp and "style-src 'self';" in csp
    assert "form-action 'self';" in csp   # no sign-in page configured: forms only to PlateShelf


def test_form_action_allows_the_configured_sign_in_pages(client, monkeypatch):
    """Forms may be redirected to the reverse proxy's sign-in page and the OIDC provider, nowhere else."""
    monkeypatch.setenv("AUTH_PORTAL_URL", "https://auth.example.com/?rd=x, http://elsewhere.example, ftp://x")
    monkeypatch.setenv("OIDC_ISSUER", "https://sso.example.com/realms/home/")
    csp = client.get("/login").headers["content-security-policy"]
    assert "form-action 'self' https://auth.example.com https://sso.example.com;" in csp
    assert " https:;" not in csp and "elsewhere" not in csp
    # Pages and API answers are never taken from a cache (iOS home-screen app), static files are
    assert client.get("/login").headers["cache-control"] == "no-cache"
    assert client.get("/healthz").headers["cache-control"] == "no-cache"
    assert "no-cache" not in client.get("/static/style.css").headers.get("cache-control", "")


def test_passkey_register_login_and_remove(client):
    assert "data-passkey-login" not in client.get("/login").text      # no passkeys yet
    login(client)
    key, r = add_passkey(client)
    assert r.status_code == 200 and r.json()["redirect"].startswith("/account")
    assert "Handy" in client.get("/account").text
    client.post("/logout")
    assert "data-passkey-login" in client.get("/login").text

    r = passkey_login(client, key)
    assert r.status_code == 200 and r.json()["redirect"] == "/history"
    assert client.get("/account").status_code == 200                  # session established
    with store.connect() as con:
        assert con.execute("SELECT last_used FROM passkeys").fetchone()[0]

    # Foreign origin, no user verification, unknown device, reused challenge: rejected
    client.post("/logout")
    assert passkey_login(client, key, origin="https://evil.test").status_code == 401
    assert passkey_login(client, key, verified=False).status_code == 401
    assert passkey_login(client, Authenticator()).json()["error"] == "Dieser Passkey ist hier nicht bekannt."
    opts = client.post("/login/passkey/options").json()
    body = {"token": opts["token"], "credential": key.get(opts["options"])}
    assert client.post("/login/passkey", json=body).status_code == 200
    client.post("/logout")
    assert client.post("/login/passkey", json=body).status_code == 401  # each challenge is valid only once

    login(client)
    pid = passkeys.for_user(1)[0]["id"]
    client.post(f"/account/passkeys/{pid}/delete")
    assert passkeys.for_user(1) == []
    client.post("/logout")
    assert passkey_login(client, key).status_code == 401


def test_event_log(client):
    assert login(client, password="falsch").status_code == 401
    login(client)
    client.post("/settings/users", data={"name": "bea", "role": "user", "password": "bea-pass-123",
                                         "repeat": "bea-pass-123"})
    bea = next(u["id"] for u in auth.list_users() if u["name"] == "bea")
    client.post(f"/settings/users/{bea}", data={"role": "viewer"})
    client.post("/settings/tokens", data={"name": "Homepage"})
    add_passkey(client, "Laptop")
    kinds = [e["kind"] for e in auth.events()]
    assert kinds[::-1] == ["login_failed", "login", "user_created", "role_changed", "token_created", "passkey_added"]
    page = client.get("/settings").text
    assert 'id="log"' in page and "Anmeldung fehlgeschlagen" in page and "bea: user → viewer" in page
    assert 'class="is-warn"' in page


def test_password_login_off_needs_another_way_in(client, monkeypatch):
    monkeypatch.setenv("PASSWORD_LOGIN", "off")
    # No OIDC and no passkey: password stays allowed, otherwise nobody could get in anymore
    assert auth.password_login() and login(client).status_code == 303
    add_passkey(client)
    assert not auth.password_login()
    client.post("/logout")
    page = client.get("/login").text
    assert 'name="password"' not in page and "data-passkey-login" in page
    assert login(client).status_code == 403
    basic = base64.b64encode(b"andreas:andreas-pass-123").decode()
    assert client.get("/api/stats", headers={"Authorization": f"Basic {basic}"}).status_code == 401


def test_login_page_triggers_no_browser_login_dialog(client, monkeypatch):
    """Issue #197: the login page polled /api/printing, whose 401 carried a Basic challenge,
    so browsers showed their own login dialog over it (even with PASSWORD_LOGIN=off)."""
    from app import print_history
    monkeypatch.setenv("PRINT_HISTORY", "true")
    running = [{"id": 1, "printer_name": "P2S", "project_id": 7, "project_name": "Geheimprojekt",
                "progress": 45, "remaining_s": 600}]
    monkeypatch.setattr(print_history, "printing_now", lambda: running)
    # Signed out: no running prints in the page and nothing that polls the API
    page = client.get("/login").text
    assert "data-live-print" not in page and "Geheimprojekt" not in page and "/p/7" not in page
    # Fetch from an open page: 401 without a challenge; scripts and the address bar still get one
    r = client.get("/api/printing", headers={"Sec-Fetch-Mode": "cors"})
    assert r.status_code == 401 and "www-authenticate" not in r.headers
    assert client.get("/api/printing").headers["www-authenticate"].startswith("Basic")
    assert client.get("/api/printing", headers={"Sec-Fetch-Mode": "navigate"}).headers["www-authenticate"]
    # Signed in: the running print shows up as before
    assert login(client).status_code == 303
    page = client.get("/").text
    assert "data-live-print" in page and "P2S: Geheimprojekt" in page
    # Password login off: no Basic challenge at all, it could never succeed
    add_passkey(client)
    client.post("/logout")
    monkeypatch.setenv("PASSWORD_LOGIN", "off")
    assert not auth.password_login()
    r = client.get("/api/printing")
    assert r.status_code == 401 and "www-authenticate" not in r.headers
    assert "data-live-print" not in client.get("/login").text


def test_passkey_endpoints_reject_malformed_json(client):
    assert client.post("/login/passkey", content=b"{bad", headers={"Content-Type": "application/json"}).status_code == 400
    assert client.post("/login/passkey", json=["not", "a", "dict"]).status_code == 400
    login(client)
    assert client.post("/account/passkeys", content=b"not-json",
                       headers={"Content-Type": "application/json"}).status_code == 400
    assert client.post("/account/passkeys", json=123).status_code == 400


def test_passkey_error_only_returns_known_messages(client, monkeypatch):
    def boom(*_args, **_kwargs):
        raise passkeys.PasskeyError("internal traceback detail")

    monkeypatch.setattr(passkeys, "authenticate", boom)
    r = client.post("/login/passkey", json={"token": "x", "credential": {}})
    assert r.status_code == 401
    assert r.json() == {"error": passkeys.FAILED}


def test_local_target_rejects_foreign_and_control_char_urls():
    from app.web import _local_target

    for ok in ("/", "/history", "/p/42?tab=1#history", "/settings?saved=1"):
        assert _local_target(ok) == ok
    for bad in (
        "",
        "https://evil.example/path",
        "http://evil.example",
        "//evil.example",
        "///evil.example",
        "/\\evil.example",
        "/\t/evil.example",
        "/\n/evil.example",
        "/history\r\nLocation: https://evil.example",
        "javascript:alert(1)",
        "evil.example/path",
    ):
        assert _local_target(bad) == "/", bad
