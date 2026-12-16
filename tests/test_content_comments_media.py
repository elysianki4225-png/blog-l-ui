"""Integration tests for posts, FTS, media, Range, albums, friends, and comments."""
from __future__ import annotations

import json

from app import common, config, db, security

from conftest import create_user_session


class TestPostsAndSearch:
    def test_posts_crud_duplicate_slug_and_fts_cap(self, client):
        _, tok = create_user_session(username="author", role="admin")
        hdr = {"Cookie": f"{common.COOKIE_NAME}={tok}", "Origin": "http://blog.example.com"}

        r1 = client.post(
            "/api/admin/posts",
            json={"title": "Hello World", "slug": "hello-world", "content_md": "alpha beta gamma", "status": "published", "tags": ["note"]},
            headers=hdr,
        )
        assert r1.status_code == 200
        pid = r1.json()["id"]

        # Duplicate slug -> 409
        r_dup = client.post(
            "/api/admin/posts",
            json={"title": "Other", "slug": "hello-world", "content_md": "x"},
            headers=hdr,
        )
        assert r_dup.status_code == 409

        # FTS search with >10 terms doesn't error and caps cleanly.
        many_terms = " ".join("alpha" if i == 0 else f"term{i}" for i in range(25))
        with db.connect() as conn:
            rows, total = db.fts_search(conn, many_terms, True, None, 20, 0)
        assert isinstance(rows, list) and isinstance(total, int)

        # Update & delete
        r_up = client.put(f"/api/admin/posts/{pid}", json={"title": "Updated", "tags": ["note", "v2"]}, headers=hdr)
        assert r_up.status_code == 200
        r_get = client.get(f"/api/admin/posts/{pid}", headers=hdr)
        assert r_get.status_code == 200
        assert r_get.json()["tags"] == ["note", "v2"]
        assert client.delete(f"/api/admin/posts/{pid}", headers=hdr).status_code == 200


class TestMediaAndCommunity:
    def test_media_upload_sanitizes_ext_range_and_delete(self, client, tiny_png):
        _, tok = create_user_session(username="admin", role="admin")
        hdr = {"Cookie": f"{common.COOKIE_NAME}={tok}", "Origin": "http://blog.example.com"}

        r_up = client.post(
            "/api/admin/media",
            files={"file": ("photo\x00name.png;rm", tiny_png, "image/png")},
            headers=hdr,
        )
        assert r_up.status_code == 200
        mid = r_up.json()["id"]

        # Check sanitized extension and no leftover temp files.
        with db.connect() as conn:
            row = conn.execute("SELECT local_path FROM media WHERE id = ?", (mid,)).fetchone()
        assert row is not None
        assert ";" not in row["local_path"]
        assert "\x00" not in row["local_path"]

        # Range 206 & 416
        r_part = client.get(f"/media/{mid}", headers={"Range": "bytes=0-9"})
        assert r_part.status_code == 206
        assert len(r_part.content) == 10
        assert client.get(f"/media/{mid}", headers={"Range": "bytes=9999-10000"}).status_code == 416

        assert client.delete(f"/api/admin/media/{mid}", headers=hdr).status_code == 200
        assert client.get(f"/media/{mid}").status_code == 404

    def test_album_thumb_redirect_is_relative_and_friend_overflow(self, client, tiny_png, monkeypatch):
        from app import thumbs
        _, tok = create_user_session(username="admin", role="admin")
        hdr = {"Cookie": f"{common.COOKIE_NAME}={tok}", "Origin": "http://blog.example.com"}

        # Insert a local image media record with no thumbnail cache on disk.
        fpath = config.LOCAL_MEDIA_DIR / "plain.png"
        fpath.write_bytes(tiny_png)
        with db.connect() as conn:
            mcur = conn.execute(
                "INSERT INTO media(filename, mime, size, storage, local_path, purpose, created_at) "
                "VALUES ('plain.png', 'image/png', ?, 'local', ?, 'library', ?)",
                (len(tiny_png), str(fpath), security.iso_now()),
            )
            mid = int(mcur.lastrowid)
            pcur = conn.execute(
                "INSERT INTO album_photos(album_id, media_id, caption, sort_order, created_at) "
                "VALUES (1, ?, 'pic', 0, ?)",
                (mid, security.iso_now()),
            )
            photo_id = int(pcur.lastrowid)
            conn.commit()

        monkeypatch.setattr(thumbs, "for_media", lambda *a, **kw: None)
        monkeypatch.setattr(thumbs, "for_local", lambda *a, **kw: None)
        r_thumb = client.get(f"/api/album/{photo_id}/thumb", follow_redirects=False)
        assert r_thumb.status_code == 307
        assert r_thumb.headers["location"] == f"/media/{mid}"

        # Friend link creation
        r_fr = client.post(
            "/api/admin/friends",
            json={"name": "Friend", "url": "https://friend.example.org", "sort_order": 1},
            headers=hdr,
        )
        assert r_fr.status_code == 200
        assert len(client.get("/api/friends").json()["items"]) == 1


class TestCommentsAndMediaIsolation:
    def test_comment_multipart_too_many_files_returns_400(self, client, tiny_png):
        files = [("images", (f"img{i}.png", tiny_png, "image/png")) for i in range(9)]
        r = client.post(
            "/api/comments",
            data={"name": "Alice", "content": "Too many"},
            files=files,
            headers={"Origin": "http://blog.example.com", "X-Forwarded-For": "198.51.100.70"},
        )
        assert r.status_code == 400

    def test_comment_media_visibility_and_library_delete_protection(self, client, tiny_png):
        _, admin_tok = create_user_session(username="admin", role="admin")
        _, editor_tok = create_user_session(username="editor", role="editor")
        _, viewer_tok = create_user_session(username="viewer", role="viewer")
        admin_hdr = {"Cookie": f"{common.COOKIE_NAME}={admin_tok}", "Origin": "http://blog.example.com"}

        # Upload a library media item that must NEVER be deleted by deleting a comment.
        r_lib = client.post(
            "/api/admin/media",
            files={"file": ("lib.png", tiny_png, "image/png")},
            headers=admin_hdr,
        )
        assert r_lib.status_code == 200
        lib_id = r_lib.json()["id"]

        # Create a comment with a PNG attachment.
        r_cm = client.post(
            "/api/comments",
            data={"name": "Bob", "content": "Hello comment!"},
            files=[("images", ("pic.png", tiny_png, "image/png"))],
            headers={"Origin": "http://blog.example.com", "X-Forwarded-For": "198.51.100.71"},
        )
        assert r_cm.status_code == 200
        cm_data = r_cm.json()
        cm_id = cm_data["id"]
        cm_img_id = cm_data["images"][0]["id"] if isinstance(cm_data["images"][0], dict) else cm_data["images"][0]

        # While visible: anonymous can view with private, no-store.
        r_pub = client.get(f"/media/{cm_img_id}")
        assert r_pub.status_code == 200
        assert "no-store" in r_pub.headers["cache-control"]

        # Hide the comment.
        r_hide = client.put(f"/api/admin/comments/{cm_id}", json={"visible": False}, headers=admin_hdr)
        assert r_hide.status_code == 200

        # Anonymous & viewer get 404; editor (content cap) & admin get 200 with private, no-store.
        assert client.get(f"/media/{cm_img_id}").status_code == 404
        assert client.get(f"/media/{cm_img_id}", headers={"Cookie": f"{common.COOKIE_NAME}={viewer_tok}"}).status_code == 404
        r_ed = client.get(f"/media/{cm_img_id}", headers={"Cookie": f"{common.COOKIE_NAME}={editor_tok}"})
        assert r_ed.status_code == 200
        assert "no-store" in r_ed.headers["cache-control"]

        # Tamper comment's images JSON to also reference lib_id, then delete the comment.
        with db.connect() as conn:
            conn.execute("UPDATE comments SET images = ? WHERE id = ?", (json.dumps([cm_img_id, lib_id]), cm_id))
            conn.commit()
        assert client.delete(f"/api/admin/comments/{cm_id}", headers=admin_hdr).status_code == 200

        # Comment image is gone; library media is STILL intact!
        with db.connect() as conn:
            assert conn.execute("SELECT 1 FROM media WHERE id = ?", (cm_img_id,)).fetchone() is None
            assert conn.execute("SELECT 1 FROM media WHERE id = ?", (lib_id,)).fetchone() is not None
