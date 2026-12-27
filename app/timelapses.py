# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Schnuecks
"""Timelapse videos fetched from printers after completed prints.

Videos are stored in the library under ``.timelapses/`` (next to ``.photos/`` and
``.trash/``) so the library scanner ignores them and database backups stay small.
The printer is only read from; PlateShelf never deletes files on the printer.

To avoid downloading old videos on first enable (and to avoid relying on printer
timezones in filenames), the first sync records all existing remote filenames as
a baseline. When a print finishes as ``completed``, newly appearing video files
are fetched during the regular serial printer sync and linked to that print job.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path

from . import store

log = logging.getLogger("plateshelf")

TIMELAPSE_DIR = ".timelapses"
ALLOWED_EXTS = (".mp4", ".avi")
MAX_FILE_BYTES = 500 * 1024 * 1024  # 500 MB cap per video
FETCH_DELAY_S = 25.0                # give the printer time to finish writing/muxing the file
PENDING_WINDOW_S = 30 * 60          # match newly finished prints within 30 minutes
NAME_RE = re.compile(r"^job_\d+\.(mp4|avi)$")
_BASELINE_MARKER = ""
_timers_lock = threading.Lock()
_timers: dict[str, threading.Timer] = {}


def env_setting() -> bool | None:
    """TIMELAPSE_IMPORT from the environment, or None if the setting in the database applies."""
    raw = os.environ.get("TIMELAPSE_IMPORT")
    if raw is None or not raw.strip():
        return None
    return raw.strip().lower() in ("1", "true", "yes", "on", "ja")


def enabled() -> bool:
    """Off by default: fetch timelapse videos after completed prints when enabled."""
    env = env_setting()
    if env is not None:
        return env
    return bool(store.get_settings().get("zeitraffer", 0))


def set_enabled(on: bool) -> None:
    store.save_settings({"zeitraffer": 1 if on else 0})


def limit_mb() -> int | None:
    """Optional local storage limit in MB (None = unlimited)."""
    raw = store.get_settings().get("zeitraffer_limit_mb")
    if raw in (None, "", 0, 0.0):
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def set_limit_mb(mb: int | None) -> None:
    store.save_settings({"zeitraffer_limit_mb": int(mb) if mb and mb > 0 else None})


def folder() -> Path:
    return store.LIBRARY_DIR / TIMELAPSE_DIR


def is_timelapse_name(name: str) -> bool:
    """Only flat .mp4/.avi filenames without path separators or hidden prefixes."""
    if not name or "/" in name or "\\" in name or name.startswith(".") or name in (".", ".."):
        return False
    return name.lower().endswith(ALLOWED_EXTS)


def path_of(name: str | None) -> Path | None:
    if not name or not NAME_RE.fullmatch(name):
        return None
    path = folder() / name
    return path if path.is_file() else None


def media_type(name: str) -> str:
    return "video/x-msvideo" if name.lower().endswith(".avi") else "video/mp4"


def is_valid_video_header(path: Path, ext: str) -> bool:
    """Quick sanity check so half-written or non-video files are not kept."""
    try:
        with path.open("rb") as fh:
            head = fh.read(32)
    except OSError:
        return False
    if len(head) < 12:
        return False
    if ext == ".mp4":
        return b"ftyp" in head[:32]
    if ext == ".avi":
        return head[:4] == b"RIFF" and head[8:12] == b"AVI "
    return False


def usage() -> tuple[int, int]:
    """Return (file_count, total_bytes) of stored timelapse videos."""
    root = folder()
    if not root.is_dir():
        return 0, 0
    count = 0
    total = 0
    for entry in root.iterdir():
        if NAME_RE.fullmatch(entry.name) and entry.is_file():
            try:
                total += entry.stat().st_size
                count += 1
            except OSError:
                pass
    return count, total


def delete_for_job(job_id: int) -> bool:
    """Remove the local timelapse video for a print job; returns True if a video was removed."""
    with store.connect() as con:
        row = con.execute("SELECT timelapse FROM print_jobs WHERE id = ?", (job_id,)).fetchone()
        name = row["timelapse"] if row else None
        if not name:
            return False
        con.execute("UPDATE print_jobs SET timelapse = NULL WHERE id = ?", (job_id,))
    if path := path_of(name):
        path.unlink(missing_ok=True)
    return True


def enforce_limit(*, keep_job_id: int | None = None) -> int:
    """If a storage limit is set, delete the oldest local timelapses until within the limit."""
    max_mb = limit_mb()
    if not max_mb:
        return 0
    cap = max_mb * 1024 * 1024
    _count, total = usage()
    if total <= cap:
        return 0

    removed = 0
    with store.connect() as con:
        rows = con.execute(
            """SELECT id, timelapse FROM print_jobs
               WHERE timelapse IS NOT NULL
               ORDER BY COALESCE(ended, started) ASC, id ASC"""
        ).fetchall()
        referenced = {r["timelapse"] for r in rows}

    # First clean up any unreferenced files in .timelapses/
    root = folder()
    if root.is_dir():
        orphans = [p for p in root.iterdir()
                   if NAME_RE.fullmatch(p.name) and p.is_file() and p.name not in referenced]
        orphans.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0)
        for orphan in orphans:
            if total <= cap:
                break
            try:
                size = orphan.stat().st_size
                orphan.unlink(missing_ok=True)
                total -= size
                removed += 1
            except OSError:
                pass

    # Then drop oldest linked timelapses (never deleting the one just fetched)
    for r in rows:
        if total <= cap:
            break
        if keep_job_id is not None and r["id"] == keep_job_id:
            continue
        p = path_of(r["timelapse"])
        size = p.stat().st_size if p else 0
        if delete_for_job(r["id"]):
            total -= size
            removed += 1
    if removed:
        log.info("%d ältere Zeitraffer wegen Speicherlimit (%d MB) entfernt", removed, max_mb)
    return removed


def schedule_fetch(printer_id: str) -> None:
    """Ask for a printer sync shortly after a print completes so the timelapse is fetched promptly."""
    if not enabled():
        return
    if os.environ.get("BACKGROUND_TASKS", "true").lower() in ("0", "false", "no", "off"):
        return
    from . import printer_import

    def trigger() -> None:
        with _timers_lock:
            _timers.pop(printer_id, None)
        printer_import.request_sync()

    with _timers_lock:
        old = _timers.pop(printer_id, None)
        if old is not None:
            old.cancel()
        timer = threading.Timer(FETCH_DELAY_S, trigger)
        timer.daemon = True
        _timers[printer_id] = timer
        timer.start()


class _CappedWriter:
    def __init__(self, fh, limit: int):
        self.fh, self.left = fh, limit

    def write(self, data: bytes) -> int:
        self.left -= len(data)
        if self.left < 0:
            raise OSError("Zeitraffer größer als erlaubt")
        return self.fh.write(data)


def sync_for_printer(printer: dict, source) -> int:
    """Fetch new timelapses for recently completed prints using an already-open printer source.

    Returns the number of fetched timelapses. Never deletes files on the printer.
    """
    if not enabled() or not hasattr(source, "list_timelapses"):
        return 0
    from . import print_history
    if printer["id"] in print_history.disabled_printers():
        return 0
    try:
        remote = [f for f in source.list_timelapses() if is_timelapse_name(f.get("name", ""))]
    except Exception as exc:  # noqa: BLE001
        log.debug("%s: Zeitraffer-Ordner nicht verfügbar: %s", printer["name"], exc)
        return 0

    now = time.time()
    pid = printer["id"]
    with store.connect() as con:
        known = {r["remote_name"] for r in con.execute(
            "SELECT remote_name FROM printer_timelapses WHERE printer = ?", (pid,))}
        if _BASELINE_MARKER not in known:
            # First time for this printer: record existing videos as baseline without downloading them
            con.execute(
                "INSERT OR IGNORE INTO printer_timelapses (printer, remote_name, job_id, seen) VALUES (?, ?, NULL, ?)",
                (pid, _BASELINE_MARKER, now),
            )
            for f in remote:
                con.execute(
                    "INSERT OR IGNORE INTO printer_timelapses (printer, remote_name, job_id, seen) "
                    "VALUES (?, ?, NULL, ?)",
                    (pid, f["name"], now),
                )
            return 0

        new_files = [f for f in remote if f["name"] not in known]
        if not new_files:
            return 0

        # Do not touch new files while a print is still running on this printer
        running = con.execute(
            "SELECT 1 FROM print_jobs WHERE printer = ? AND status = 'running' AND hidden = 0 "
            "AND COALESCE(updated, started) > ?",
            (pid, now - PENDING_WINDOW_S),
        ).fetchone()
        if running:
            return 0

        pending = [dict(r) for r in con.execute(
            """SELECT id, ended, started FROM print_jobs
               WHERE printer = ? AND status = 'completed' AND hidden = 0 AND timelapse IS NULL
                 AND COALESCE(ended, started) >= ?
               ORDER BY COALESCE(ended, started) ASC, id ASC""",
            (pid, now - PENDING_WINDOW_S),
        )]

    if not pending:
        # No recently completed print waiting: mark new files (e.g. cancelled prints) as seen
        with store.connect() as con:
            for f in new_files:
                con.execute(
                    "INSERT OR IGNORE INTO printer_timelapses (printer, remote_name, job_id, seen) "
                    "VALUES (?, ?, NULL, ?)",
                    (pid, f["name"], now),
                )
        return 0

    # Match oldest pending completed print to oldest valid new remote file (sorted by name/timestamp)
    new_files.sort(key=lambda f: f["name"])
    fetched = 0
    pending_idx = 0
    dest_dir = folder()
    dest_dir.mkdir(parents=True, exist_ok=True)
    leftover: list[dict] = []
    for entry in new_files:
        if pending_idx >= len(pending):
            leftover.append(entry)
            continue
        job = pending[pending_idx]
        size = int(entry.get("size") or 0)
        if size <= 0:
            continue  # still being written
        if size > MAX_FILE_BYTES:
            log.warning("%s: Zeitraffer %s überspringen (%d MB > %d MB)",
                        printer["name"], entry["name"], size // (1024 * 1024), MAX_FILE_BYTES // (1024 * 1024))
            with store.connect() as con:
                con.execute(
                    "INSERT OR IGNORE INTO printer_timelapses (printer, remote_name, job_id, seen) "
                    "VALUES (?, ?, NULL, ?)",
                    (pid, entry["name"], now),
                )
            continue

        ext = ".avi" if entry["name"].lower().endswith(".avi") else ".mp4"
        final_name = f"job_{job['id']}{ext}"
        tmp = dest_dir / f".{final_name}-{uuid.uuid4().hex[:8]}.part"
        try:
            with tmp.open("wb") as fh:
                source.fetch_timelapse(entry["name"], _CappedWriter(fh, max(size, 1)))
            actual = tmp.stat().st_size
            if size and actual != size:
                raise OSError(f"unvollständig ({actual} von {size} Byte)")
            if not is_valid_video_header(tmp, ext):
                raise OSError("ungültiges Videoformat")
            os.replace(tmp, dest_dir / final_name)
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: Zeitraffer %s konnte nicht geholt werden: %s", printer["name"], entry["name"], exc)
            tmp.unlink(missing_ok=True)
            continue

        with store.connect() as con:
            con.execute("UPDATE print_jobs SET timelapse = ? WHERE id = ?", (final_name, job["id"]))
            con.execute(
                "INSERT OR REPLACE INTO printer_timelapses (printer, remote_name, job_id, seen) VALUES (?, ?, ?, ?)",
                (pid, entry["name"], job["id"], now),
            )
        enforce_limit(keep_job_id=job["id"])
        fetched += 1
        pending_idx += 1
        log.info("%s: Zeitraffer %s für Druck %d übernommen", printer["name"], entry["name"], job["id"])

    # If more new files appeared than completed jobs, mark leftover ones as seen so they don't shift later jobs
    if leftover:
        with store.connect() as con:
            for extra in leftover:
                con.execute(
                    "INSERT OR IGNORE INTO printer_timelapses (printer, remote_name, job_id, seen) "
                    "VALUES (?, ?, NULL, ?)",
                    (pid, extra["name"], now),
                )
    return fetched
