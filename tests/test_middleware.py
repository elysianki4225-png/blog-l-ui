"""Integration tests for ASGI middleware, proxy schemes, CSRF, CORS, Turnstile, and visit queue."""
from __future__ import annotations

import json

from app import common, cors, db, main, security, site_config

from conftest import create_user_session, set_setting, write_runtime_config


class TestHostScopeAndHeaders:
    def test_host_scope_ipv6_and_exact_matching(self):
        write_runtime_config(blog_host="", admin_host="")
        assert main._host_scope("[::1]:8080") == "blog"
        assert main._host_scope("admin.example.com:8443") == "admin"
        assert main._host_scope("adminx.example.com") == "blog"

        write_runtime_config(blog_host="blog.example.com", admin_host="panel.example.com")
        assert main._host_scope("PANEL.EXAMPLE.COM.:443") == "admin"
        assert main._host_scope("admin.example.com") == "blog"
        assert main._host_scope("blog.example.com") == "blog"

    def test_scope_headers_merges_duplicates(self):
        scope = {
            "headers": [
                (b"Cookie", b"a=1"),
                (b"cookie", b"b=2"),
                (b"X-Forwarded-For", b"203.0.113.1"),
                (b"x-forwarded-for", b"173.245.48.10"),
            ]
        }
        merged = main._scope_headers(scope)
        assert merged["cookie"] == "a=1; b=2"
        assert merged["x-forwarded-for"] == "203.0.113.1, 173.245.48.10"


class TestAdminHostSecurityHeaders:
    def test_admin_host_root_robots_and_static(self, make_client):
        write_runtime_config(blog_host="blog.example.com", admin_host="admin.example.com")

        admin_c = make_client(base_url="http://admin.example.com")
        r_root = admin_c.get("/")
        assert r_root.status_code == 200
        assert r_root.headers["x-frame-options"] == "DENY"
        assert r_root.headers["x-robots-tag"] == "noindex, nofollow"
        assert "no-store" in r_root.headers["cache-control"]
        assert r_root.headers["content-security-policy"] == main.ADMIN_CSP

        r_robots = admin_c.get("/robots.txt")
        assert r_robots.status_code == 200
        assert "Disallow: /" in r_robots.text

        r_static = admin_c.get("/static/admin/admin.js")
        assert r_static.status_code == 200
        assert "no-store" not in r_static.headers.get("cache-control", "")

        blog_c = make_client(base_url="http://blog.example.com")
        r_blog = blog_c.get("/")
        assert r_blog.status_code == 200
        assert r_blog.headers["x-frame-options"] == "SAMEORIGIN"
        assert r_blog.headers["content-security-policy"] == main.BLOG_CSP
        assert "Allow: /" in blog_c.get("/robots.txt").text


class TestCsrfAndCors:
    def test_https_behind_loopback_caddy_and_spoof_rejection(self, make_client):
        _, token = create_user_session()
        c_loop = make_client(base_url="http://admin.example.com", client=("127.0.0.1", 50000))
        # Same-origin HTTPS behind Caddy loopback proxy -> allowed (reaches handler, not 403 CSRF).
        r_ok = c_loop.post(
            "/api/admin/sessions/revoke-others",
            headers={
                "Origin": "https://admin.example.com",
                "X-Forwarded-Proto": "https",
                "Cookie": f"{common.COOKIE_NAME}={token}",
            },
        )
        assert r_ok.status_code == 200

        # Non-loopback peer spoofing X-Forwarded-Proto: https -> 403 CSRF!
        c_ext = make_client(base_url="http://admin.example.com", client=("198.51.100.20", 50000))
        r_spoof = c_ext.post(
            "/api/admin/sessions/revoke-others",
            headers={
                "Origin": "https://admin.example.com",
                "X-Forwarded-Proto": "https",
                "Cookie": f"{common.COOKIE_NAME}={token}",
            },
        )
        assert r_spoof.status_code == 403

    def test_cloudflare_flexible_csrf_and_spoof_rejection(self, make_client):
        _, token = create_user_session()
        c_loop = make_client(base_url="http://admin.example.com", client=("127.0.0.1", 50000))
        cf_headers = {
            "Origin": "https://admin.example.com",
            "X-Forwarded-Proto": "http",
            "X-Forwarded-For": "173.245.48.10",
            "CF-Connecting-IP": "203.0.113.10",
            "CF-Visitor": '{"scheme":"https"}',
            "Cookie": f"{common.COOKIE_NAME}={token}",
        }
        assert c_loop.post("/api/admin/sessions/revoke-others", headers=cf_headers).status_code == 200

        # Non-CF hop spoofing CF-Visitor -> 403
        spoof_headers = {**cf_headers, "X-Forwarded-For": "198.51.100.99"}
        assert c_loop.post("/api/admin/sessions/revoke-others", headers=spoof_headers).status_code == 403

    def test_origin_ok_loopback_host_honors_cf_proxy(self):
        cfg = site_config.load()
        cfg.admin.host = "admin.example.com"
        cfg.admin.tls_mode = "off"
        cfg.admin.http_port = 80
        cfg.admin.cf_proxy = True
        site_config.save(cfg)

        scope = {
            "type": "http",
            "scheme": "http",
            "client": ("127.0.0.1", 12345),
            "headers": [
                (b"host", b"127.0.0.1:8080"),
                (b"origin", b"https://admin.example.com"),
            ],
        }
        assert main._origin_ok(scope) is True

    def test_cors_whitelist_allows_same_origin_https_via_loopback(self, make_client):
        set_setting("cors_enabled", "1")
        set_setting("cors_mode", "whitelist")
        set_setting("cors_origins", "https://allowed.example.org\n*.sub.example.org")
        cors.invalidate_cache()

        c = make_client(base_url="http://blog.example.com", client=("127.0.0.1", 50000))
        # Same-origin HTTPS behind loopback Caddy must pass even when whitelist doesn't list self.
        r_same = c.get(
            "/api/posts",
            headers={"Origin": "https://blog.example.com", "X-Forwarded-Proto": "https"},
        )
        assert r_same.status_code == 200

        # Whitelisted subdomain allowed; apex rejected.
        assert c.get("/api/posts", headers={"Origin": "https://a.sub.example.org"}).status_code == 200
        assert c.get("/api/posts", headers={"Origin": "https://sub.example.org"}).status_code == 403
        assert c.get("/api/posts", headers={"Origin": "https://evil.example.net"}).status_code == 403


class TestSpaAndGuards:
    def test_serve_spa_hides_raw_templates_and_returns_json_404(self, client):
        r_idx = client.get("/index.html")
        assert r_idx.status_code == 200
        assert "window.__INITIAL_HOME__" in r_idx.text or "text/html" in r_idx.headers["content-type"]

        r_gate = client.get("/gate.html")
        assert r_gate.status_code == 200
        assert "__SITE_KEY__" not in r_gate.text
        assert "__NEXT_URL__" not in r_gate.text

        r_missing_api = client.get("/api/does-not-exist")
        assert r_missing_api.status_code == 404
        assert r_missing_api.headers["content-type"].startswith("application/json")

    def test_maintenance_mode_and_early_html_headers(self, make_client):
        write_runtime_config(blog_host="blog.example.com", admin_host="admin.example.com")
        set_setting("maintenance_enabled", "1")
        set_setting("maintenance_message", "升级维护中")

        blog_c = make_client(base_url="http://blog.example.com")
        r = blog_c.get("/", headers={"X-Forwarded-For": "93.184.216.3"})
        assert r.status_code == 503
        assert "升级维护中" in r.text
        assert r.headers["retry-after"] == "3600"
        assert r.headers["x-content-type-options"] == "nosniff"
        assert "content-security-policy" in r.headers

        # Admin host remains accessible.
        admin_c = make_client(base_url="http://admin.example.com")
        assert admin_c.get("/api/admin/status", headers={"X-Forwarded-For": "93.184.216.3"}).status_code == 200

    def test_antiscrape_blocks_scraper_with_security_headers(self, client):
        set_setting("antiscrape_enabled", "1")
        set_setting("risk_scan_block", "0")
        r = client.get("/", headers={"User-Agent": "HTTrack/3.0", "X-Forwarded-For": "93.184.216.40"})
        assert r.status_code == 403
        assert r.headers["x-content-type-options"] == "nosniff"
        assert "content-security-policy" in r.headers

    def test_risk_guard_blocks_scanner_and_invalidates_immediately(self, client):
        set_setting("antiscrape_enabled", "0")
        headers = {"User-Agent": "sqlmap/1.7", "X-Forwarded-For": "93.184.216.44"}
        r1 = client.get("/api/posts", headers=headers)
        assert r1.status_code == 403
        assert r1.headers["x-content-type-options"] == "nosniff"
        assert r1.headers["x-robots-tag"] == "noindex, nofollow"

        # Disabling risk_scan_block must take effect immediately (no 5s stale cache).
        set_setting("risk_scan_block", "0")
        r2 = client.get("/api/posts", headers=headers)
        assert r2.status_code == 200

    def test_blocked_ip_cannot_read_public_api_via_admin_host(self, make_client):
        write_runtime_config(blog_host="blog.example.com", admin_host="admin.example.com")
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO ip_blocks(cidr, reason, created_at) VALUES ('93.184.216.99/32', 'test', ?)",
                (security.iso_now(),),
            )
            conn.commit()
        security.invalidate_blocklist()
        admin_c = make_client(base_url="http://admin.example.com")
        hdr = {"X-Forwarded-For": "93.184.216.99"}
        # Admin emergency surface still reachable.
        assert admin_c.get("/api/admin/status", headers=hdr).status_code == 200
        # Public API blocked even on admin_host, with baseline security headers.
        r_pub = admin_c.get("/api/posts", headers=hdr)
        assert r_pub.status_code == 403
        assert r_pub.headers["x-content-type-options"] == "nosniff"
        assert "content-security-policy" in r_pub.headers

    def test_healthz(self, client):
        r = client.get("/healthz")
        assert r.status_code == 200


class TestTurnstileMiddleware:
    def test_api_guard_only_missing_keys_does_not_block_html(self, client):
        set_setting("turnstile_enabled", "1")
        set_setting("turnstile_api_guard", "1")
        set_setting("turnstile_blog_gate", "0")

        assert client.get("/").status_code == 200
        assert client.get("/api/posts").status_code == 503
        assert client.post("/api/visit/activity", json={"event_id": "a" * 32, "duration_seconds": 5, "path": "/"}).status_code == 503

    def test_blog_gate_missing_keys_blocks_both_html_and_api(self, client):
        set_setting("turnstile_enabled", "1")
        set_setting("turnstile_blog_gate", "1")

        r_html = client.get("/")
        assert r_html.status_code == 503
        assert "content-security-policy" in r_html.headers
        assert client.get("/api/posts").status_code == 503

    def test_blog_gate_single_pass_substitution(self, client):
        set_setting("site_title", "Blog __SITE_KEY__ __NEXT_URL__")
        set_setting("turnstile_enabled", "1")
        set_setting("turnstile_blog_gate", "1")
        set_setting("turnstile_site_key", "REAL_SITE_KEY_XYZ")
        set_setting("turnstile_secret", "REAL_SECRET_KEY_XYZ")

        r = client.get("/post/hello")
        assert r.status_code == 200
        assert "<span>Blog __SITE_KEY__ __NEXT_URL__</span>" in r.text
        assert r.text.count("REAL_SITE_KEY_XYZ") == 1
        assert "content-security-policy" in r.headers

        r_api = client.get("/api/posts")
        assert r_api.status_code == 403

    def test_api_guard_exhaustion_does_not_rate_limit_verify(self, client):
        set_setting("turnstile_enabled", "1")
        set_setting("turnstile_api_guard", "1")
        set_setting("turnstile_site_key", "SITE_K")
        set_setting("turnstile_secret", "SECRET_K")

        ip_hdr = {"X-Forwarded-For": "93.184.216.60"}
        statuses = [client.get("/api/posts", headers=ip_hdr).status_code for _ in range(45)]
        assert 403 in statuses

        # /api/turnstile/verify has its own SharedWindow("ts-verify") namespace, so it must NOT 429.
        r_verify = client.post("/api/turnstile/verify", json={"token": "", "purpose": "blog"}, headers=ip_hdr)
        assert r_verify.status_code != 429


class TestVisitQueueAndActivity:
    def test_visit_queue_bounded_on_db_failure(self, monkeypatch):
        monkeypatch.setattr(main, "_VISIT_QUEUE_MAX", 10)
        monkeypatch.setattr(main, "_VISIT_FLUSH_THRESHOLD", 5)

        def fail_connect():
            raise RuntimeError("db unavailable")

        monkeypatch.setattr(db, "connect", fail_connect)

        for i in range(25):
            main._enqueue_visit({
                "now": "2026-12-16T00:00:00Z",
                "day": "2026-12-16",
                "ip": f"198.51.100.{i}",
                "ip_mask": "198.51.*.*",
                "ip_tag": "tag",
                "ua": "Mozilla/5.0",
                "path": "/",
                "score": 0,
                "malicious": 0,
                "reasons": "[]",
                "is_page_view": True,
            })

        with main._visit_queue_lock:
            assert len(main._visit_queue) == 10
            assert main._visit_flush_inflight is False
            assert main._visit_flush_backoff_until > 0

    def test_process_auto_block_flushes_before_assessing(self, monkeypatch):
        set_setting("auto_block", "1")
        main._enqueue_visit({
            "now": security.iso_now(),
            "day": security.today_str(),
            "ip": "93.184.216.91",
            "ip_mask": "198.51.*.*",
            "ip_tag": "tag",
            "ua": "Mozilla/5.0",
            "path": "/.env",
            "score": 90,
            "malicious": 1,
            "reasons": json.dumps(["敏感路径探测"]),
            "is_page_view": False,
        })
        seen_count = {}

        def fake_assess(ip: str):
            with db.connect() as conn:
                seen_count["n"] = conn.execute(
                    "SELECT COUNT(*) FROM visit_log WHERE ip_raw = ?", (ip,)
                ).fetchone()[0]
            return {"block": False}

        monkeypatch.setattr(security, "assess_ip", fake_assess)
        main._process_auto_block("93.184.216.91", security.iso_now(), 1)
        assert seen_count["n"] == 1

    def test_visit_activity_skips_self_ip_and_accepts_https_proxy(self, client):
        body = {"event_id": "0123456789abcdef0123456789abcdef", "duration_seconds": 12, "path": "/post/hi"}
        # Self IP (127.0.0.1) returns 204 without writing.
        r_self = client.post("/api/visit/activity", json=body)
        assert r_self.status_code == 204
        with db.connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM visit_activity").fetchone()[0] == 0

        # Public IP behind loopback HTTPS Caddy -> 204 and recorded.
        r_pub = client.post(
            "/api/visit/activity",
            json=body,
            headers={
                "Origin": "https://blog.example.com",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-For": "93.184.216.12",
            },
        )
        assert r_pub.status_code == 204
        with db.connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM visit_activity").fetchone()[0] == 1
