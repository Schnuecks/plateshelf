# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Schnuecks
import ftplib
import struct
import time

from fastapi.testclient import TestClient

from app import auth, main, print_history as ph, printer_import as pi, store, timelapses as tl

PRINTER = {"name": "P2S", "id": "SER_P2S", "code": "12345678", "ip": "192.0.2.10", "kind": "bambu"}
FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 2048
FAKE_AVI = b"RIFF" + struct.pack("<I", 64) + b"AVI " + b"\x00" * 60


class FakeTimelapseFtp:
    """Mock FTPS server with both print files and /timelapse/ videos."""

    def __init__(self, videos: dict[str, bytes] | None = None):
        self.videos = dict(videos or {})

    def __call__(self, _printer):
        return self

    def retrlines(self, cmd, cb):
        if cmd == "LIST /":
            return
        if cmd == "LIST /cache":
            raise ftplib.error_perm("550 No such directory")
        if cmd == "LIST /timelapse":
            for name, data in sorted(self.videos.items()):
                cb(f"-rwxr-xr-x 1 103 107 {len(data)} Dec 19 19:13 {name}")
            return
        raise ftplib.error_perm("550 Unknown")

    def retrbinary(self, cmd, cb, blocksize=8192):
        if cmd.startswith("RETR /timelapse/"):
            name = cmd.removeprefix("RETR /timelapse/")
            if name in self.videos:
                cb(self.videos[name])
                return
        raise ftplib.error_perm("550 No such file")

    def quit(self):
        pass


def test_timelapse_baseline_skips_old_videos_and_fetches_new_completed(lib):
    ftp = FakeTimelapseFtp({"video_2026-12-01_10-00-00.mp4": FAKE_MP4})
    assert not tl.enabled()

    # Disabled by default: nothing fetched and no baseline stored
    res0 = pi.sync_printer(PRINTER, connect=ftp)
    assert res0["ok"] and res0["timelapses"] == 0
    assert tl.usage() == (0, 0)

    # Enable timelapses: first sync records existing file as baseline without downloading it
    tl.set_enabled(True)
    res1 = pi.sync_printer(PRINTER, connect=ftp)
    assert res1["ok"] and res1["timelapses"] == 0
    assert tl.usage() == (0, 0)

    # A running print starts and a new file appears while still printing -> do not fetch yet
    now = time.time()
    ph.record(PRINTER, "job-1", "running", remote_name="Benchy", started=now - 60)
    ftp.videos["video_2026-12-19_21-13-48.mp4"] = FAKE_MP4
    res_running = pi.sync_printer(PRINTER, connect=ftp)
    assert res_running["ok"] and res_running["timelapses"] == 0

    # Once completed, the new video is fetched and linked to job-1
    ph.record(PRINTER, "job-1", "completed", ended=now)
    res2 = pi.sync_printer(PRINTER, connect=ftp)
    assert res2["ok"] and res2["timelapses"] == 1
    assert tl.usage() == (1, len(FAKE_MP4))

    jobs = ph.recent()
    assert len(jobs) == 1 and jobs[0]["timelapse"] == f"job_{jobs[0]['id']}.mp4"
    assert tl.path_of(jobs[0]["timelapse"]).read_bytes() == FAKE_MP4

    # Second sync does not download again
    res3 = pi.sync_printer(PRINTER, connect=ftp)
    assert res3["ok"] and res3["timelapses"] == 0


def test_timelapse_ignores_cancelled_print_videos_and_rejects_corrupt_header(lib):
    tl.set_enabled(True)
    ftp = FakeTimelapseFtp()
    # Baseline on an empty /timelapse/ directory still works via the sentinel marker
    assert pi.sync_printer(PRINTER, connect=ftp)["timelapses"] == 0

    # Video from a cancelled print (no completed job waiting) is marked seen and skipped
    now = time.time()
    ph.record(PRINTER, "cancelled-1", "cancelled", remote_name="Fail", started=now - 30, ended=now - 5)
    ftp.videos["video_cancelled.mp4"] = FAKE_MP4
    assert pi.sync_printer(PRINTER, connect=ftp)["timelapses"] == 0
    assert tl.usage() == (0, 0)

    # Corrupt file header is rejected and leaves no .part file behind
    ph.record(PRINTER, "ok-1", "completed", remote_name="Good", started=now - 20, ended=now)
    ftp.videos["video_corrupt.mp4"] = b"NOT A VIDEO" * 10
    assert pi.sync_printer(PRINTER, connect=ftp)["timelapses"] == 0
    assert tl.usage() == (0, 0)
    assert not list(tl.folder().glob("*.part"))

    # Valid AVI file for the same pending completed print succeeds
    ftp.videos["video_valid.avi"] = FAKE_AVI
    assert pi.sync_printer(PRINTER, connect=ftp)["timelapses"] == 1
    job = ph.recent()[0]
    assert job["timelapse"].endswith(".avi")


def test_timelapse_storage_limit_trims_oldest_and_delete_job_cleans_up(lib):
    tl.set_enabled(True)
    now = time.time()
    big_a = b"\x00\x00\x00\x18ftypmp42" + b"a" * (600 * 1024)
    big_b = b"\x00\x00\x00\x18ftypmp42" + b"b" * (600 * 1024)

    ftp = FakeTimelapseFtp()
    assert pi.sync_printer(PRINTER, connect=ftp)["timelapses"] == 0

    ph.record(PRINTER, "old", "completed", remote_name="Old", started=now - 120, ended=now - 60)
    ftp.videos["video_01.mp4"] = big_a
    assert pi.sync_printer(PRINTER, connect=ftp)["timelapses"] == 1

    # Limit to 1 MB: adding a second 600 KB video exceeds 1 MB and removes the oldest one
    tl.set_limit_mb(1)
    ph.record(PRINTER, "new", "completed", remote_name="New", started=now - 30, ended=now)
    ftp.videos["video_02.mp4"] = big_b
    assert pi.sync_printer(PRINTER, connect=ftp)["timelapses"] == 1

    jobs = {j["job_key"]: j for j in ph.recent()}
    assert jobs["old"]["timelapse"] is None  # trimmed, but job stays in history
    assert jobs["new"]["timelapse"] is not None
    assert tl.usage()[0] == 1

    # Deleting the print job also removes its local video file
    ph.delete(jobs["new"]["id"])
    assert tl.usage() == (0, 0)


def test_timelapse_routes_settings_and_viewer_permissions(lib, monkeypatch):
    monkeypatch.setenv("SCAN_INTERVAL", "3600")
    monkeypatch.setattr(pi, "request_sync", lambda: None)
    tl.set_enabled(False)

    now = time.time()
    ph.record(PRINTER, "j-mp4", "completed", remote_name="Vase", started=now - 60, ended=now)
    ph.record(PRINTER, "j-avi", "completed", remote_name="Clip", started=now - 30, ended=now)
    jobs = {j["job_key"]: j for j in ph.recent()}
    mp4_id, avi_id = jobs["j-mp4"]["id"], jobs["j-avi"]["id"]

    tl.folder().mkdir(parents=True, exist_ok=True)
    (tl.folder() / f"job_{mp4_id}.mp4").write_bytes(FAKE_MP4)
    (tl.folder() / f"job_{avi_id}.avi").write_bytes(FAKE_AVI)
    with store.connect() as con:
        con.execute("UPDATE print_jobs SET timelapse = ? WHERE id = ?", (f"job_{mp4_id}.mp4", mp4_id))
        con.execute("UPDATE print_jobs SET timelapse = ? WHERE id = ?", (f"job_{avi_id}.avi", avi_id))

    with TestClient(main.app) as client:
        # Settings form toggles feature, saves limit, and shows storage usage
        page = client.get("/settings").text
        assert "2 Zeitraffer-Videos gespeichert" in page
        r = client.post("/settings/timelapses", data={"timelapse_enabled": "1", "limit_mb": "500"},
                        follow_redirects=False)
        assert r.status_code == 303
        assert tl.enabled() and tl.limit_mb() == 500

        # History page links to timelapse
        hist = client.get("/history").text
        assert f"/history/{mp4_id}/timelapse" in hist
        assert f"/history/{avi_id}/timelapse" in hist
        # Removing a print deletes its video for good: the question before says so, for single and several prints
        assert hist.count("Der Zeitraffer dazu wird endgültig gelöscht.") == 2
        assert hist.count("data-bulk-item data-timelapse") == 2 and "data-confirm-timelapse=" in hist

        # MP4 page uses native <video>, AVI page loads MJPEG canvas player
        mp4_page = client.get(f"/history/{mp4_id}/timelapse").text
        assert f'<video controls preload="metadata" playsinline src="/timelapse/{mp4_id}"></video>' in mp4_page
        avi_page = client.get(f"/history/{avi_id}/timelapse").text
        assert f'data-mjpeg-avi="/timelapse/{avi_id}"' in avi_page
        assert "/static/timelapse.js" in avi_page

        # Streaming and attachment download
        stream = client.get(f"/timelapse/{mp4_id}")
        assert stream.status_code == 200 and stream.content == FAKE_MP4
        assert stream.headers["content-type"].startswith("video/mp4")
        dl = client.get(f"/timelapse/{avi_id}?download=1")
        assert dl.status_code == 200 and dl.content == FAKE_AVI
        assert "attachment" in dl.headers.get("content-disposition", "")

        # Viewer role can watch & download, but cannot delete
        monkeypatch.setenv("AUTH", "on")
        auth.create_user("admin", "AdminPass123!", "admin")
        auth.create_user("viewer", "ViewerPass123!", "viewer")
        client.post("/login", data={"user": "viewer", "password": "ViewerPass123!"})
        assert client.get(f"/history/{mp4_id}/timelapse").status_code == 200
        assert client.get(f"/timelapse/{mp4_id}").status_code == 200
        assert client.post(f"/history/{mp4_id}/timelapse/delete", data={"next": "/history"}).status_code == 403
        assert tl.path_of(f"job_{mp4_id}.mp4") is not None

        # Admin can delete the timelapse while keeping the job in history
        client.post("/logout")
        client.post("/login", data={"user": "admin", "password": "AdminPass123!"})
        d = client.post(f"/history/{mp4_id}/timelapse/delete", data={"next": "/history"}, follow_redirects=False)
        assert d.status_code == 303 and "timelapse_deleted=1" in d.headers["location"]
        assert tl.path_of(f"job_{mp4_id}.mp4") is None
        assert ph.get(mp4_id)["timelapse"] is None
        hist = client.get("/history").text
        assert hist.count("Der Zeitraffer dazu wird endgültig gelöscht.") == hist.count("data-bulk-item data-timelapse") == 1
        assert client.get(f"/history/{mp4_id}/timelapse").status_code == 404
