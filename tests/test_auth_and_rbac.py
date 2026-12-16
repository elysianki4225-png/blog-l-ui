"""Integration tests for setup, auth, session cookie shadowing, RBAC, bulk accounts, and passkeys."""
from __future__ import annotations

import pytest

from app import common, db, passkeys, security

from conftest import create_user_session, write_runtime_config


class TestSetupAndLogin:
    def test_setup_requires_token_and_invalidates_cache(self, client, monkeypatch):
        write_runtime_config(setup_token="12345678")
        # Prime settings cache before setup.
        assert common.setup_done() is False
        assert client.get("/api/admin/status").json()["setup_done"] is False

        r_bad = client.post(
            "/api/admin/setup",
            json={"username": "rootadmin", "password": "StrongPassword123!", "setup_token": "00000000"},
            headers={"Origin": "http://blog.example.com"},
        )
        assert r_bad.status_code == 403

        r_ok = client.post(
            "/api/admin/setup",
            json={"username": "rootadmin", "password": "StrongPassword123!", "setup_token": "12345678"},
            headers={"Origin": "http://blog.example.com"},
        )
        assert r_ok.status_code == 200
        assert common.COOKIE_NAME in r_ok.cookies
        assert common.setup_done() is True

        # Second setup blocked.
        r_dup = client.post(
            "/api/admin/setup",
            json={"username": "other", "password": "StrongPassword123!", "setup_token": "12345678"},
            headers={"Origin": "http://blog.example.com"},
        )
        assert r_dup.status_code == 409

    def test_cookie_shadowing_list_and_revoke_others(self, client):
        uid, tok_valid = create_user_session(username="alice", role="admin")
        with db.connect() as conn:
            tok_other, _ = common.make_session(conn, uid, "other-device", ip="198.51.100.2")
            conn.commit()

        shadow_cookie = f"{common.COOKIE_NAME}=stale_expired_token; {common.COOKIE_NAME}={tok_valid}"
        r_me = client.get("/api/admin/me", headers={"Cookie": shadow_cookie})
        assert r_me.status_code == 200
        assert r_me.json()["username"] == "alice"

        r_list = client.get("/api/admin/sessions", headers={"Cookie": shadow_cookie})
        assert r_list.status_code == 200
        items = r_list.json()["items"]
        assert len(items) == 2
        assert sum(1 for item in items if item["current"]) == 1

        r_rev = client.post(
            "/api/admin/sessions/revoke-others",
            headers={"Cookie": shadow_cookie, "Origin": "http://blog.example.com"},
        )
        assert r_rev.status_code == 200
        assert r_rev.json()["removed"] == 1

        # Current shadowed session stays valid; other session is revoked.
        assert client.get("/api/admin/me", headers={"Cookie": shadow_cookie}).status_code == 200
        assert client.get("/api/admin/me", headers={"Cookie": f"{common.COOKIE_NAME}={tok_other}"}).status_code == 401

    def test_login_clears_only_login_window_not_comment_window(self, client):
        from app import comments
        create_user_session(username="bob", role="admin")
        ip = "93.184.216.55"
        hdr = {"Origin": "http://blog.example.com", "X-Forwarded-For": ip}
        comments._comment_hits.hit(ip, window=300)

        # Wrong password increments login failure counter.
        r_bad = client.post("/api/admin/login", json={"username": "bob", "password": "WrongPassword!"}, headers=hdr)
        assert r_bad.status_code == 401

        # Correct password succeeds and clears admin-login window without wiping comment hits.
        r_ok = client.post("/api/admin/login", json={"username": "bob", "password": "AdminPass123!"}, headers=hdr)
        assert r_ok.status_code == 200
        assert comments._comment_hits.count(ip, window=300) == 1

        # Logout revokes session.
        tok = r_ok.cookies.get(common.COOKIE_NAME)
        assert client.post("/api/admin/logout", headers={**hdr, "Cookie": f"{common.COOKIE_NAME}={tok}"}).status_code == 200
        assert client.get("/api/admin/me", headers={"Cookie": f"{common.COOKIE_NAME}={tok}"}).status_code == 401


class TestRbacAndBulkAccounts:
    def test_viewer_cannot_see_draft_posts_or_draft_tags(self, client):
        _, admin_tok = create_user_session(username="boss", role="admin")
        _, viewer_tok = create_user_session(username="reader", role="viewer")

        r_pub = client.post(
            "/api/admin/posts",
            json={"title": "Public", "content_md": "hi", "status": "published", "tags": ["pubtag"]},
            headers={"Cookie": f"{common.COOKIE_NAME}={admin_tok}", "Origin": "http://blog.example.com"},
        )
        assert r_pub.status_code == 200
        pub_id = r_pub.json()["id"]

        r_draft = client.post(
            "/api/admin/posts",
            json={"title": "Secret", "content_md": "shh", "status": "draft", "tags": ["secrettag"]},
            headers={"Cookie": f"{common.COOKIE_NAME}={admin_tok}", "Origin": "http://blog.example.com"},
        )
        assert r_draft.status_code == 200
        draft_id = r_draft.json()["id"]

        v_hdr = {"Cookie": f"{common.COOKIE_NAME}={viewer_tok}"}
        assert client.get(f"/api/admin/posts/{pub_id}", headers=v_hdr).status_code == 200
        assert client.get(f"/api/admin/posts/{draft_id}", headers=v_hdr).status_code == 404

        v_tags = [t["name"] for t in client.get("/api/admin/tags", headers=v_hdr).json()["items"]]
        assert "pubtag" in v_tags
        assert "secrettag" not in v_tags

        # Viewer cannot write posts or read accounts.
        assert client.post(
            "/api/admin/posts",
            json={"title": "No", "content_md": "x"},
            headers={**v_hdr, "Origin": "http://blog.example.com"},
        ).status_code == 403
        assert client.get("/api/admin/accounts", headers=v_hdr).status_code == 403

    def test_bulk_accounts_dedups_before_pbkdf2_and_validates(self, client, monkeypatch):
        _, admin_tok = create_user_session(username="existing", role="admin")
        hash_calls = []
        orig_hash = security.hash_password

        def counting_hash(pw: str) -> str:
            hash_calls.append(pw)
            return orig_hash(pw)

        monkeypatch.setattr(security, "hash_password", counting_hash)

        text = "\n".join([
            "# full line comment",
            "existing:ValidPass123!",
            "newuser1:Pass#WithHash123",
            "newuser1:AnotherPass456",
            "NEWUSER1:CaseDup789012",
            "shortpw:123",
            "bad user:ValidPass123!",
        ])
        r = client.post(
            "/api/admin/accounts/bulk",
            json={"text": text, "role": "viewer"},
            headers={"Cookie": f"{common.COOKIE_NAME}={admin_tok}", "Origin": "http://blog.example.com"},
        )
        assert r.status_code == 200
        body = r.json()
        assert len(body["created"]) == 1
        assert body["created"][0]["username"] == "newuser1"
        assert len(hash_calls) == 1
        assert hash_calls[0] == "Pass#WithHash123"
        assert len(body["skipped"]) == 3
        assert len(body["invalid"]) == 2


class TestPasskeysValidation:
    @pytest.mark.parametrize("bad_id", [None, "", 123, ["a"], "x" * 2049])
    def test_authentication_finish_rejects_invalid_credential_id(self, bad_id, monkeypatch):
        from starlette.requests import Request
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": "POST", "scheme": "https", "path": "/api/admin/passkeys/login/finish",
            "raw_path": b"/api/admin/passkeys/login/finish", "query_string": b"",
            "headers": [(b"host", b"example.com")], "client": ("127.0.0.1", 12345),
            "server": ("example.com", 443),
        }
        monkeypatch.setattr(passkeys, "_consume_challenge", lambda *a, **kw: None)
        monkeypatch.setattr(passkeys, "client_challenge", lambda cred: b"challenge")
        with pytest.raises(passkeys.PasskeyError):
            passkeys.authentication_finish(Request(scope), {"id": bad_id}, "login")
