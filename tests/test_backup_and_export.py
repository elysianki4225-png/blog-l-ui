"""Integration and unit tests for backup/restore, settings sanitization, and frontend_export."""
from __future__ import annotations

import io
import json
import zipfile

import pytest

from app import admin_core, community, db, frontend_export, security


class TestSettingsSanitization:
    @pytest.mark.parametrize("bad_val", [float("inf"), float("-inf"), float("nan")])
    def test_sanitize_setting_rejects_non_finite_float(self, bad_val):
        with pytest.raises(ValueError):
            admin_core._sanitize_setting("proxy_cache_mb", bad_val)

    @pytest.mark.parametrize("raw,expected", [("TRUE", "1"), ("Yes", "1"), ("ON", "1"), ("FALSE", "0"), ("", "0"), (True, "1")])
    def test_sanitize_setting_switches_case_insensitive(self, raw, expected):
        assert admin_core._sanitize_setting("comments_enabled", raw) == expected

    def test_mark_missing_ad_images_handles_bool_and_overflow(self):
        items = [
            {"kind": "image", "media_id": True},
            {"kind": "image", "media_id": float("inf")},
            {"kind": "image", "media_id": 999999},
        ]
        admin_core._mark_missing_ad_images(items)
        assert "missing" not in items[0]
        assert "missing" not in items[1]
        assert items[2].get("missing") is True


class TestBackupAndRestore:
    def test_build_backup_backfills_default_on_settings(self):
        payload = json.loads(admin_core.build_backup_payload().decode("utf-8"))
        settings = payload["settings"]
        assert settings["comments_enabled"] == "1"
        assert settings["ip_mask_enabled"] == "1"
        assert settings["risk_scan_block"] == "1"
        assert settings["antiscrape_enabled"] == "1"
        assert settings["proxy_cache_mb"] == "64"

    def test_restore_clears_visit_activity_fixes_post_tags_and_filters_comment_media(self):
        # Seed stale visit_activity row that must be cleared on restore.
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO visit_activity(event_id, ts, ip_raw, ip_mask, ip_tag, path, duration_seconds, ua, fingerprint) "
                "VALUES ('a' || '0000000000000000000000000000001', ?, '93.184.216.34', '93.184.*.*', 'old', '/old', 10, 'ua', '{}')",
                (security.iso_now(),),
            )
            conn.commit()

        bundle = json.loads(admin_core.build_backup_payload().decode("utf-8"))
        bundle["posts"] = [
            {
                "id": None,
                "title": "Restored Without ID",
                "slug": "restored-no-id",
                "content_md": "hello",
                "excerpt": "hi",
                "status": "published",
                "tags": ["alpha", "beta"],
                "created_at": security.iso_now(),
                "updated_at": security.iso_now(),
                "published_at": security.iso_now(),
            }
        ]
        bundle["media"] = [
            {"id": 10, "filename": "lib.png", "mime": "image/png", "size": 10, "storage": "local", "purpose": "library", "created_at": security.iso_now()},
            {"id": 11, "filename": "cm.png", "mime": "image/png", "size": 10, "storage": "local", "purpose": "comment", "created_at": security.iso_now()},
        ]
        bundle["comments"] = [
            {
                "id": 1,
                "name": "Eve",
                "email": "",
                "content": "nice",
                "status": "visible",
                "images": json.dumps([10, 11]),
                "created_at": security.iso_now(),
            }
        ]
        admin_core.restore_from_bundle(json.dumps(bundle).encode("utf-8"))

        with db.connect() as conn:
            # visit_activity cleared
            assert conn.execute("SELECT COUNT(*) FROM visit_activity").fetchone()[0] == 0

            # post_tags linked to cur.lastrowid
            post = conn.execute("SELECT id FROM posts WHERE slug = 'restored-no-id'").fetchone()
            assert post is not None
            tags = [r["tag"] for r in conn.execute("SELECT tag FROM post_tags WHERE post_id = ? ORDER BY tag", (post["id"],)).fetchall()]
            assert tags == ["alpha", "beta"]

            # comment images only keeps purpose='comment' media (11), not library (10)
            cm = conn.execute("SELECT images FROM comments WHERE id = 1").fetchone()
            assert json.loads(cm["images"]) == [11]

            # default-on settings preserved across round-trip
            for k, expected in (
                ("comments_enabled", "1"),
                ("ip_mask_enabled", "1"),
                ("risk_scan_block", "1"),
                ("antiscrape_enabled", "1"),
                ("proxy_cache_mb", "64"),
            ):
                row = conn.execute("SELECT value FROM settings WHERE key = ?", (k,)).fetchone()
                assert row is not None and row["value"] == expected

    def test_restore_albums_handles_overflow_and_invalid_ids(self):
        with db.connect() as conn:
            community.restore_albums(
                conn,
                [
                    {"id": True, "name": "BadBoolId", "sort_order": float("inf")},
                    {"id": 5, "name": "Valid", "sort_order": 2},
                ],
            )
            conn.execute(
                "INSERT INTO media(id, filename, mime, size, storage, purpose, created_at) "
                "VALUES (100, 'a.png', 'image/png', 1, 'local', 'library', ?)",
                (security.iso_now(),),
            )
            community.restore_album(
                conn,
                [
                    {"media_id": float("inf"), "album_id": 5},
                    {"media_id": True, "album_id": 5},
                    {"media_id": 100, "album_id": 5, "sort_order": float("nan")},
                ],
            )
            conn.commit()
            rows = conn.execute("SELECT media_id, album_id, sort_order FROM album_photos").fetchall()
        assert [(r["media_id"], r["album_id"], r["sort_order"]) for r in rows] == [(100, 5, 0)]


class TestFrontendExport:
    def test_build_zip_produces_valid_archive(self):
        base = frontend_export.api_base("blog.example.com", "https")
        assert base == "https://blog.example.com"
        data, filename = frontend_export.build_zip(base, "blog.example.com")
        assert filename.endswith(".zip")
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            names = set(zf.namelist())
            assert all(not n.startswith("/") and ".." not in n.split("/") for n in names)
            assert "index.html" in names
            assert "_headers" in names
            assert "README.txt" in names or "README.md" in names
            idx = zf.read("index.html").decode("utf-8")
            assert "https://blog.example.com" in idx
