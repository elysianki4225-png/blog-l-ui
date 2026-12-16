"""Unit tests for shared_limits, common helpers, site_guard, config, and db."""
from __future__ import annotations

import concurrent.futures
import sqlite3
import time

import pytest
from starlette.requests import Request

from app import common, config, db, shared_limits, site_guard

from conftest import set_setting


def _fake_request(
    *,
    scheme: str = "http",
    peer: str = "127.0.0.1",
    headers: list[tuple[str, str]] | None = None,
) -> Request:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": scheme,
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or [])],
        "client": (peer, 12345),
        "server": ("blog.example.com", 80),
    }
    return Request(scope)


class TestSharedWindow:
    def test_namespaces_are_isolated(self):
        w_api = shared_limits.SharedWindow("ts-api")
        w_verify = shared_limits.SharedWindow("ts-verify")
        ip = "198.51.100.77"
        for i in range(1, 6):
            assert w_api.hit(ip, window=60) == i
        assert w_verify.count(ip, window=60) == 0
        assert w_verify.hit(ip, window=60) == 1
        assert w_api.count(ip, window=60) == 5

    def test_clear_only_removes_own_namespace_and_positive_windows(self):
        w_login = shared_limits.SharedWindow("admin-login")
        w_comment = shared_limits.SharedWindow("comment")
        ip = "198.51.100.88"
        w_login.hit(ip, window=300)
        w_comment.hit(ip, window=300)

        # Simulate a semaphore / non-window row sharing the exact same base_key with window_seconds = 0.
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO rate_limits(base_key, window_seconds, bucket, count, expires_at) "
                "VALUES (?, 0, 1, 1, ?)",
                (f"rl:admin-login:{ip}", time.time() + 60),
            )
            conn.commit()

        w_login.clear(ip)
        assert w_login.count(ip, window=300) == 0
        assert w_comment.count(ip, window=300) == 1
        with db.connect() as conn:
            sem = conn.execute(
                "SELECT count FROM rate_limits WHERE base_key = ? AND window_seconds = 0",
                (f"rl:admin-login:{ip}",),
            ).fetchone()
        assert sem is not None and sem["count"] == 1

    def test_empty_namespace_backwards_compatible(self):
        w_raw = shared_limits.SharedWindow()
        assert w_raw.hit("plain-key", window=60) == 1
        assert w_raw.count("plain-key", window=60) == 1


class TestSafeRowId:
    @pytest.mark.parametrize(
        "bad",
        [True, False, None, 0, -1, -999, "", "abc", float("inf"), float("-inf"), float("nan"), 10**40, 2**63, {}, []],
    )
    def test_rejects_invalid(self, bad):
        assert common.safe_row_id(bad) == 0

    @pytest.mark.parametrize("good,expected", [(1, 1), ("42", 42), (common.MAX_SQLITE_INT, common.MAX_SQLITE_INT)])
    def test_accepts_valid(self, good, expected):
        assert common.safe_row_id(good) == expected


class TestIpAndSchemeHelpers:
    def test_is_cf_ip_unwraps_ipv4_mapped_ipv6(self):
        assert common._is_cf_ip("173.245.48.1") is True
        assert common._is_cf_ip("::ffff:173.245.48.1") is True
        assert common._is_cf_ip("2400:cb00::1") is True
        assert common._is_cf_ip("198.51.100.1") is False
        assert common._is_cf_ip("::ffff:198.51.100.1") is False

    def test_is_loopback_ip(self):
        assert common.is_loopback_ip("127.0.0.1") is True
        assert common.is_loopback_ip("::1") is True
        assert common.is_loopback_ip("::ffff:127.0.0.1") is True
        assert common.is_loopback_ip("198.51.100.1") is False
        assert common.is_loopback_ip("not-an-ip") is False

    def test_client_ip_from_parts_cf_peer_empty_xff(self):
        headers = {"cf-connecting-ip": "203.0.113.55"}
        assert common.client_ip_from_parts("173.245.48.10", headers) == "203.0.113.55"
        assert common.client_ip_from_parts("::ffff:173.245.48.10", headers) == "203.0.113.55"

    def test_client_ip_from_parts_loopback_and_cf_hop(self):
        headers = {"x-forwarded-for": "10.0.0.1, 173.245.48.10", "cf-connecting-ip": "203.0.113.99"}
        assert common.client_ip_from_parts("127.0.0.1", headers) == "203.0.113.99"

    def test_client_ip_from_parts_ignores_spoofed_headers_from_public_peer(self):
        headers = {"x-forwarded-for": "127.0.0.1", "cf-connecting-ip": "127.0.0.1"}
        assert common.client_ip_from_parts("198.51.100.42", headers) == "198.51.100.42"

    def test_client_ip_from_parts_preserves_invalid_xff(self):
        assert common.client_ip_from_parts("127.0.0.1", {"x-forwarded-for": "garbage"}) == "garbage"

    def test_trusted_request_scheme(self):
        # Loopback proxy X-Forwarded-Proto (comma-separated)
        assert common.trusted_request_scheme("127.0.0.1", {"x-forwarded-proto": "https, http"}, "http") == "https"
        # Non-loopback spoofed X-Forwarded-Proto ignored
        assert common.trusted_request_scheme("198.51.100.5", {"x-forwarded-proto": "https"}, "http") == "http"
        # Verified CF Flexible scheme overrides http XFP
        cf_headers = {
            "x-forwarded-proto": "http",
            "x-forwarded-for": "173.245.48.10",
            "cf-connecting-ip": "203.0.113.5",
            "cf-visitor": '{"scheme":"https"}',
        }
        assert common.trusted_request_scheme("127.0.0.1", cf_headers, "http") == "https"
        # Missing/invalid CF-Connecting-IP rejects CF-Visitor
        bad_cf = {**cf_headers, "cf-connecting-ip": "bad"}
        assert common.trusted_request_scheme("127.0.0.1", bad_cf, "http") == "http"
        # Non-CF peer spoofing CF-Visitor rejected
        assert common.trusted_request_scheme("198.51.100.5", cf_headers, "http") == "http"

    def test_cookie_secure_precedence(self):
        req_https_origin = _fake_request(peer="127.0.0.1", headers=[("origin", "https://blog.example.com")])
        assert common.cookie_secure(req_https_origin) is True

        req_http_origin = _fake_request(
            peer="127.0.0.1",
            headers=[("origin", "http://blog.example.com"), ("x-forwarded-proto", "https")],
        )
        assert common.cookie_secure(req_http_origin) is False

        req_xfp_multi = _fake_request(peer="127.0.0.1", headers=[("x-forwarded-proto", "https, http")])
        assert common.cookie_secure(req_xfp_multi) is True

        req_spoofed_xfp = _fake_request(peer="198.51.100.5", headers=[("x-forwarded-proto", "https")])
        assert common.cookie_secure(req_spoofed_xfp) is False

    def test_session_tokens_dedup_quotes_and_cap(self):
        parts = [f"myblog_session=tok{i}" for i in range(25)]
        parts.insert(1, 'myblog_session="tok0"')
        req = _fake_request(headers=[("cookie", "; ".join(parts))])
        tokens = common.session_tokens(req)
        assert len(tokens) == common.MAX_SESSION_COOKIES == 16
        assert tokens[0] == "tok0"
        assert len(set(tokens)) == 16


class TestSiteGuardConfigAndDb:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("", site_guard.DEFAULT_LOG_RETENTION_HOURS),
            ("   ", site_guard.DEFAULT_LOG_RETENTION_HOURS),
            ("not-a-number", site_guard.DEFAULT_LOG_RETENTION_HOURS),
            ("0", 1),
            ("-5", 1),
            ("24", 24),
            ("999999", site_guard.MAX_LOG_RETENTION_HOURS),
        ],
    )
    def test_log_retention_hours(self, raw, expected):
        set_setting("log_retention_hours", raw)
        assert site_guard.log_retention_hours() == expected

    def test_safe_local_media_path_blocks_traversal_and_symlinks(self, tmp_path):
        good = config.LOCAL_MEDIA_DIR / "ok.txt"
        good.write_text("hi", encoding="utf-8")
        assert config.safe_local_media_path(str(good)) == good.resolve()

        outside = tmp_path / "secret.txt"
        outside.write_text("nope", encoding="utf-8")
        assert config.safe_local_media_path(str(outside)) is None
        assert config.safe_local_media_path(str(config.LOCAL_MEDIA_DIR / ".." / "secret.txt")) is None

        link = config.LOCAL_MEDIA_DIR / "link.txt"
        link.symlink_to(outside)
        assert config.safe_local_media_path(str(link)) is None

    def test_get_secret_key_concurrent_single_value(self, monkeypatch, tmp_path):
        secret_file = tmp_path / "secret_key"
        monkeypatch.setattr(config, "DATA_DIR", tmp_path)
        monkeypatch.setattr(config, "SECRET_FILE", secret_file)

        def _worker():
            monkeypatch.setattr(config, "_secret_key_cache", "")
            return config.get_secret_key()

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(lambda _: _worker(), range(6)))
        assert len(set(results)) == 1
        assert len(results[0]) >= 32
        assert secret_file.read_text(encoding="utf-8").strip() == results[0]

    def test_pooled_connection_rollback_and_close_on_commit_failure(self, monkeypatch):
        class BrokenConn(db._PooledConnection):
            pass

        conn = sqlite3.connect(":memory:", factory=BrokenConn)
        conn._pooled = True
        called = {"rollback": 0, "close": 0}

        def bad_commit():
            raise sqlite3.OperationalError("disk I/O error")

        def bad_rollback():
            called["rollback"] += 1
            raise sqlite3.OperationalError("cannot rollback")

        orig_close = sqlite3.Connection.close

        def track_close():
            called["close"] += 1
            orig_close(conn)

        monkeypatch.setattr(conn, "commit", bad_commit)
        monkeypatch.setattr(conn, "rollback", bad_rollback)
        monkeypatch.setattr(conn, "close", track_close)

        with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
            with conn:
                pass
        assert called == {"rollback": 1, "close": 1}
