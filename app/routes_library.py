# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Schnuecks
"""Overview, projects, files, upload, trash and print history."""
from __future__ import annotations

import filecmp
import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, RedirectResponse
from starlette.background import BackgroundTask

from . import gcode_file, i18n, photos, print_history, print_send, printer_import, render, statistics, store, \
    timelapses, trash
from .i18n import fmt_date, fmt_num, gettext as _
from .projects import _key_settings, file_stamp, load_projects, natural_key
from .web import JOB_STATUSES, ONE_YEAR, STATUSES, _local_target, can_edit, templates

router = APIRouter()
log = logging.getLogger("plateshelf")
PAGE = 60  # Projects per step in the overview; keeps large libraries fast


@router.get("/")
def index(request: Request, q: str = "", material: str = "", color: str = "", printer: str = "", status: str = "",
          tag: str = "", sort: str = "neu", printed: str = "", limit: int = PAGE):
    with store.connect() as con:
        projects = load_projects(con)
    for p in projects:
        p["color_families"] = {
            fam for f in p["filaments"]
            if (fam := statistics.color_family(f.get("color") or "")) != "Unbekannt"
        }
    all_materials = sorted({m for p in projects for m in p["materials"]})
    present_colors = {c for p in projects for c in p["color_families"]}
    all_colors = [fam for fam in statistics.FAMILY_SWATCH if fam != "Unbekannt" and fam in present_colors]
    if color and color not in statistics.FAMILY_SWATCH:
        color = ""
    all_printers = sorted({m for p in projects for m in p["printers"]})
    all_tags = sorted({t for p in projects for t in p["tag_list"]}, key=str.lower)

    ql = q.lower().strip()
    def match(p):
        if ql:
            hay = " ".join([p["name"], p["notes"], p["tags"], *(f["path"] for f in p["files"]),
                            *(o for x in p["plates"] for o in x["objects"])]).lower()
            if ql not in hay:
                return False
        return ((not material or material in p["materials"]) and (not color or color in p["color_families"])
                and (not printer or printer in p["printers"])
                and (status == "" or p["status"] == ("" if status == "ohne" else status))
                and (printed != "ja" or p["prints"] > 0) and (printed != "nein" or p["prints"] == 0)
                and (printed != "teilweise" or 0 < p["plates_printed"] < p["plate_count"])
                and (not tag or tag in p["tag_list"]))

    shown = [p for p in projects if match(p)]
    keys = {
        "neu": (lambda p: -p["latest"]),
        "name": (lambda p: p["name"].lower()),
        "dauer": (lambda p: -p["time_s"]),
        "gewicht": (lambda p: -p["weight_g"]),
        "gedruckt": (lambda p: (-p["last_printed"], -p["latest"])),  # never printed ones go last
        "haeufig": (lambda p: (-p["prints"], -p["last_printed"])),
    }
    shown.sort(key=keys.get(sort, keys["neu"]))
    if sort in ("neu", "gedruckt") or sort not in keys:
        # Running prints count as the newest: on top, the one finishing next first; the rest keeps its order
        shown.sort(key=lambda p: (0, p["printing"]["remaining_s"] is None, p["printing"]["remaining_s"] or 0)
                   if p.get("printing") else (1, False, 0))
    totals = {
        "count": len(shown),
        "time_s": sum(p["time_s"] for p in shown),
        "weight_g": sum(p["weight_g"] for p in shown),
    }
    limit = max(PAGE, limit)
    more = dict(request.query_params, limit=str(limit + PAGE)) if len(shown) > limit else None
    return templates.TemplateResponse(request, "index.html", {
        "projects": shown[:limit], "hidden_count": max(0, len(shown) - limit),
        "more_url": "/?" + urlencode(more) if more else None, "totals": totals, "q": q, "material": material,
        "color": color, "printer": printer, "status": status, "tag": tag, "sort": sort, "printed": printed,
        "all_materials": all_materials, "all_colors": all_colors, "all_printers": all_printers, "all_tags": all_tags,
        "scan": store.last_scan, "psync": printer_import.state, "library_version": store.library_version(),
    })


def _layer_key(layer) -> str:
    try:
        return f"{float(layer):.2f}" if layer else ""
    except ValueError:
        return ""


def _layer_label(layer) -> str:
    key = _layer_key(layer)
    return fmt_num(float(key), 2, "mm") if key else ""


SAME_SLICE = 0.05  # print time and weight may differ this much between two slices that count as the same


def _same_slice(a: dict, b: dict) -> bool:
    """Practically the same slice of a plate: same layer height and filaments, nearly the same time and weight
    (e.g. the plate was sliced again for exporting all plates)."""
    def close(x, y):
        return bool(x and y) and abs(x - y) <= SAME_SLICE * max(x, y)

    def filaments(pl):
        return sorted((f.get("type") or "", (f.get("color") or "").upper()) for f in pl.get("filaments") or [])

    return (_layer_key(a["_version"][1]) == _layer_key(b["_version"][1]) and filaments(a) == filaments(b)
            and close(a["prediction_s"], b["prediction_s"]) and close(a["weight_g"], b["weight_g"]))


def _without_repeated_slices(strip: list[dict]) -> list[dict]:
    """Each plate once if its versions are practically the same slice: the printed one, otherwise the newest.
    Versions that really differ (e.g. another layer height) stay side by side."""
    groups: dict = {}
    for pl in strip:
        if pl["sliced"]:
            groups.setdefault(pl["_sort"][:2], []).append(pl)
    dropped = set()
    for group in groups.values():
        kept: list[dict] = []
        for pl in sorted(group, key=lambda x: (not x.get("printed"), -(x["_version"][0] or 0))):
            if any(_same_slice(pl, k) for k in kept):
                dropped.add(id(pl))
            else:
                kept.append(pl)
    return [pl for pl in strip if id(pl) not in dropped]


@router.get("/p/{pid}")
def project(request: Request, pid: int):
    with store.connect() as con:
        projects = {p["id"]: p for p in load_projects(con)}
        if pid not in projects:
            raise HTTPException(404, _("Projekt nicht gefunden"))
        p = projects[pid]
        rows = con.execute("SELECT * FROM files WHERE project_id = ? AND missing = 0", (pid,)).fetchall()
        file_rows = {r["id"]: dict(r) for r in sorted(rows, key=lambda r: natural_key(r["path"]))}
        labels = printer_import.printer_labels(con)
    for f in file_rows.values():
        f["printer"] = labels.get(f["path"], f["printer"])
    origins = printer_import.origin_for([f["path"] for f in file_rows.values()])
    designer = None
    for f in file_rows.values():
        f["origin"] = origins.get(f["path"])
        model = json.loads(f.pop("model_json") or "{}")
        f["v"] = file_stamp(f)
        model["photo_urls"] = [f"/photo/{f['id']}/{n}?v={f['v']}" for n in model.pop("photos", [])]
        f["model"] = model
        if designer is None and (model.get("title") or model["photo_urls"]):
            designer = model
        settings = json.loads(f.pop("settings_json") or "{}")
        f["key_settings"] = _key_settings(settings)
        f["plates"] = [x for x in p["plates"] if x["file_id"] == f["id"]]
        f["extra_plates"] = [x for x in p["extra_plates"] if x["file_id"] == f["id"]]
        f["all_plates"] = sorted(f["plates"] + f["extra_plates"], key=lambda x: x["idx"])
    # Plate bar across all files of the project, in natural order
    strip = []
    for f in file_rows.values():
        source = (f["model"].get("title") or "").strip().lower()
        for pl in f["all_plates"]:
            strip.append({**pl, "fid": f["id"], "v": pl.get("v", f["v"]), "file_name": f["path"].split("/")[-1],
                          "_sort": (source, pl["idx"], -(f["mtime"] or 0), natural_key(f["path"])),
                          "_version": (f["mtime"], f["layer_height"])})
    strip.sort(key=lambda x: x["_sort"])
    strip = _without_repeated_slices(strip)
    # Same plate sliced several times (e.g. resliced and printed again): make versions
    # distinguishable by date and layer height, newest first
    seen: dict = {}
    for pl in strip:
        if pl["sliced"]:
            seen.setdefault(pl["_sort"][:2], []).append(pl)
    twice = False
    for group in seen.values():
        if len({pl["fid"] for pl in group}) > 1:
            twice = True
            for pl in group:
                mtime, layer = pl["_version"]
                pl["version"] = " · ".join(x for x in (fmt_date(mtime) if mtime else "", _layer_label(layer)) if x)
    # Versions with different layer heights: selection above the bar, newest first
    versions = []
    if twice:
        newest: dict = {}
        for f in file_rows.values():
            f["vkey"] = _layer_key(f["layer_height"])
            newest[f["vkey"]] = max(newest.get(f["vkey"], 0), f["mtime"] or 0)
        if len(newest) > 1:
            versions = [{"key": k, "label": _layer_label(k) or _("ohne Angabe")}
                        for k in sorted(newest, key=lambda k: -newest[k])]
        for pl in strip:
            pl["vkey"] = file_rows[pl["fid"]]["vkey"]
    others = sorted((o for o in projects.values() if o["id"] != pid), key=lambda o: o["name"].lower())
    jobs = print_history.jobs_for([f["path"] for f in file_rows.values()])
    printed = print_history.printed_usage(jobs, {f["path"]: f["plates"] for f in file_rows.values()})
    printed_prints = sum(1 for j in jobs if j["status"] == "completed")
    names = {f["path"]: f["path"].split("/")[-1] for f in file_rows.values()}
    for j in jobs:
        j["file_name"] = names.get(j["local_path"], "")
    # Running prints with a known plate: prominent link to the live position in the 3D preview
    live_jobs = []
    for j in jobs if print_history.live_view_enabled() else []:
        if j["status"] == "running" and (j["updated"] or j["started"] or 0) > time.time() - print_history.LIVE_MAX_AGE:
            if target := print_history.view_target(j):
                live_jobs.append({**j, "plate_idx": target[1]})
    with store.connect() as con:
        dupes = store.duplicates_of(con, list(file_rows))
    for f in file_rows.values():
        f["duplicates"] = dupes.get(f["id"], [])
    bambu = print_send.printers() if can_edit(request) else []
    return templates.TemplateResponse(request, "project.html", {
        "p": p, "files": list(file_rows.values()), "others": others, "designer": designer,
        "writable": _library_writable(), "strip": strip, "jobs": jobs, "versions": versions, "printed": printed,
        "live_jobs": live_jobs,
        "printed_g": sum(e["used_g"] for e in printed), "printed_prints": printed_prints,
        "photos": photos.list_photos(p["group_key"]), "photo_max_mb": photos.MAX_UPLOAD_MB,
        "can_print": can_edit(request) and bool(bambu),
        "print_busy": bool(bambu) and print_send.all_busy(bambu),
    })


# --- Own photos ---------------------------------------------------------------

def _group_key(pid: int) -> str:
    with store.connect() as con:
        row = con.execute("SELECT group_key FROM projects WHERE id = ?", (pid,)).fetchone()
    if not row:
        raise HTTPException(404, _("Projekt nicht gefunden"))
    return row["group_key"]


@router.post("/p/{pid}/photos")
async def photos_upload(pid: int, files: list[UploadFile] = File(...)):
    _require_writable()
    key = await run_in_threadpool(_group_key, pid)
    saved = failed = 0
    for upload in files:
        if not upload.filename:
            continue
        try:
            await run_in_threadpool(photos.save, key, upload.file)
            saved += 1
        except i18n.UserError:
            failed += 1
    if saved:  # the first photo becomes the cover image as long as there is none
        def _set_initial_cover():
            existing = photos.list_photos(key)
            if existing:
                with store.connect() as con:
                    con.execute("UPDATE projects SET cover_photo = ?, updated = ? WHERE id = ? "
                                "AND COALESCE(cover_photo, '') = ''", (existing[0], time.time(), pid))
        await run_in_threadpool(_set_initial_cover)
    return RedirectResponse(f"/p/{pid}?photos={saved}&photo_errors={failed}#photos", status_code=303)


@router.get("/p/{pid}/photos/{name}")
def photo_file(pid: int, name: str):
    path = photos.path_of(_group_key(pid), name)
    if not path:
        raise HTTPException(404)
    # Names are random and never change: cache permanently
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": f"private, max-age={ONE_YEAR}, immutable"})


@router.post("/p/{pid}/photos/{name}/cover")
def photo_cover(pid: int, name: str):
    key = _group_key(pid)
    if not photos.path_of(key, name):
        raise HTTPException(404)
    with store.connect() as con:
        current = con.execute("SELECT cover_photo FROM projects WHERE id = ?", (pid,)).fetchone()[0]
        con.execute("UPDATE projects SET cover_photo = ?, updated = ? WHERE id = ?",
                    (None if current == name else name, time.time(), pid))
    return RedirectResponse(f"/p/{pid}#photos", status_code=303)


@router.post("/p/{pid}/photos/{name}/delete")
def photo_delete(pid: int, name: str):
    _require_writable()
    key = _group_key(pid)
    photos.delete(key, name)
    with store.connect() as con:
        con.execute("UPDATE projects SET cover_photo = NULL, updated = ? WHERE id = ? AND cover_photo = ?",
                    (time.time(), pid, name))
    return RedirectResponse(f"/p/{pid}#photos", status_code=303)


HISTORY_PAGE = 100  # prints per step on the history page


@router.get("/history")
def history(request: Request, printer: str = "", status: str = "", limit: int = HISTORY_PAGE):
    if status not in JOB_STATUSES:
        status = ""
    limit = max(HISTORY_PAGE, min(limit, 100_000))
    jobs = print_history.recent(limit, printer, status)
    total = print_history.count(printer, status) if len(jobs) >= limit else len(jobs)
    more = dict(request.query_params, limit=str(limit + HISTORY_PAGE)) if total > len(jobs) else None
    now = time.time()
    for j in jobs:
        # Without a file: the printer had none to fetch (e.g. kept in its internal storage). A running
        # print gets a moment, its file is usually fetched right after the start.
        j["no_file"] = not j["project_id"] and (j["status"] != "running"
                                                or now - (j["started"] or now) > print_history.LIBRARY_GRACE)
        j["used"] = print_history.job_filaments(j)
    return templates.TemplateResponse(request, "history.html", {
        "jobs": jobs, "enabled": print_history.enabled(), "printers": printer_import.load_printers(),
        "without_file": sum(1 for j in jobs if j["no_file"]),
        "printer": printer, "status": status, "printer_names": print_history.printer_names(),
        "total": total, "hidden_count": total - len(jobs), "more_url": "/history?" + urlencode(more) if more else None,
    })


@router.get("/statistics")
def statistics_page(request: Request, period: str = Query("12m", alias="range")):
    return templates.TemplateResponse(request, "statistics.html", {"st": statistics.compute(range_key=period)})


@router.post("/history/delete")
async def history_delete_many(request: Request):
    """Several prints from the history page at once, e.g. test prints."""
    form = await request.form()
    ids = [int(x) for x in form.getlist("job") if str(x).isdigit()][:10_000]
    target = _local_target(str(form.get("next") or "/history"))
    removed = await run_in_threadpool(print_history.delete_many, ids)
    return RedirectResponse(target + ("&" if "?" in target else "?") + f"jobs_deleted={removed}", status_code=303)


@router.post("/history/{job_id}/delete")
def history_delete(job_id: int, next: str = Form("/history")):
    try:
        print_history.delete(job_id)
    except KeyError:
        raise HTTPException(404, _("Druck nicht gefunden")) from None
    target = _local_target(next.split("#")[0])
    anchor = "#history" if target.startswith("/p/") else ""
    return RedirectResponse(target + ("&" if "?" in target else "?") + "job_deleted=1" + anchor, status_code=303)


@router.get("/history/{job_id}/assign")
def history_assign_form(request: Request, job_id: int, next: str = "/history"):
    job = print_history.get(job_id)
    if not job:
        raise HTTPException(404, _("Druck nicht gefunden"))
    suggested, files = print_history.assign_choices(job)
    groups: dict[str, list] = {}
    for f in files:
        groups.setdefault(f["project"], []).append(f)
    return templates.TemplateResponse(request, "assign.html", {
        "job": job, "suggested": suggested, "groups": groups, "next": _local_target(next)})


@router.post("/history/{job_id}/assign")
def history_assign(job_id: int, file: str = Form(""), next: str = Form("/history")):
    path = None
    if file:
        with store.connect() as con:
            row = con.execute("SELECT path FROM files WHERE id = ? AND missing = 0",
                              (int(file) if file.isdigit() else -1,)).fetchone()
        if not row:
            raise HTTPException(400, _("Datei nicht gefunden"))
        path = row["path"]
    try:
        print_history.assign(job_id, path)
    except KeyError:
        raise HTTPException(404, _("Druck nicht gefunden")) from None
    target = _local_target(next.split("#")[0])
    return RedirectResponse(target + ("&" if "?" in target else "?") + "job_assigned=1"
                            + ("#history" if target.startswith("/p/") else ""), status_code=303)


@router.post("/history/{job_id}/note")
def history_note(job_id: int, note: str = Form(""), rating: str = Form(""), next: str = Form("/history")):
    if rating not in ("", "1", "-1"):
        raise HTTPException(400, _("Unbekannte Bewertung"))
    try:
        print_history.set_note(job_id, note, int(rating) if rating else None)
    except KeyError:
        raise HTTPException(404, _("Druck nicht gefunden")) from None
    target = _local_target(next.split("#")[0])
    return RedirectResponse(target + ("#history" if target.startswith("/p/") else ""), status_code=303)


def _job_timelapse(job_id: int) -> tuple[dict, Path]:
    job = print_history.get(job_id)
    if not job or job.get("hidden"):
        raise HTTPException(404, _("Druck nicht gefunden"))
    path = timelapses.path_of(job.get("timelapse"))
    if not path:
        raise HTTPException(404, _("Zeitraffer nicht gefunden"))
    return job, path


@router.get("/history/{job_id}/timelapse")
def history_timelapse_page(request: Request, job_id: int, next: str = "/history"):
    job, path = _job_timelapse(job_id)
    name = job["timelapse"]
    return templates.TemplateResponse(request, "timelapse.html", {
        "job": job, "next": _local_target(next),
        "file_size": path.stat().st_size,
        "is_avi": name.lower().endswith(".avi"),
        "editable": can_edit(request),
    })


@router.get("/timelapse/{job_id}")
def timelapse_file(job_id: int, download: int = 0):
    job, path = _job_timelapse(job_id)
    name = job["timelapse"]
    ext = path.suffix.lower()
    if download:
        base = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_",
                      (job.get("project_name") or job.get("remote_name") or f"timelapse-{job_id}").strip()).strip(" .")
        return FileResponse(path, filename=f"{base or f'timelapse-{job_id}'}{ext}",
                            media_type=timelapses.media_type(name))
    return FileResponse(path, media_type=timelapses.media_type(name))


@router.post("/history/{job_id}/timelapse/delete")
def history_timelapse_delete(job_id: int, next: str = Form("/history")):
    job = print_history.get(job_id)
    if not job or job.get("hidden"):
        raise HTTPException(404, _("Druck nicht gefunden"))
    timelapses.delete_for_job(job_id)
    target = _local_target(next.split("#")[0])
    return RedirectResponse(target + ("&" if "?" in target else "?") + "timelapse_deleted=1"
                            + ("#history" if target.startswith("/p/") else ""), status_code=303)


def _safe_url(value: str) -> str:
    url = value.strip()
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise HTTPException(400, _("Ungültige Quell-URL (nur http:// oder https:// erlaubt)"))
    return url


@router.post("/p/{pid}")
def update_project(pid: int, name: str = Form(...), notes: str = Form(""), tags: str = Form(""),
                   source_url: str = Form(""), status: str = Form("")):
    if status not in STATUSES:
        raise HTTPException(400, _("Unbekannter Status"))
    clean_url = _safe_url(source_url)
    tags = _merge_tags(tags)
    with store.connect() as con:
        con.execute(
            "UPDATE projects SET name=?, notes=?, tags=?, source_url=?, status=?, updated=? WHERE id=?",
            (name.strip() or _("Ohne Namen"), notes, tags, clean_url, status, time.time(), pid),
        )
    return RedirectResponse(f"/p/{pid}?saved=1", status_code=303)


def _merge_tags(*parts: str) -> str:
    return ", ".join(dict.fromkeys(t.strip() for part in parts for t in part.split(",") if t.strip()))


def _to_trash(con, file_ids: list[int], kind: str) -> int:
    try:
        return trash.delete(con, file_ids, kind)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except OSError as exc:
        log.warning("Verschieben in den Papierkorb fehlgeschlagen: %s", exc)
        raise HTTPException(500, _("Die Dateien ließen sich nicht in den Papierkorb verschieben.")) from None


def _bulk_trash(ids: list[int]) -> int:
    moved = 0
    for pid in ids:
        # One transaction per project: if one fails, those already moved stay recorded in the trash
        with store.connect() as con:
            fids = [r["id"] for r in con.execute("SELECT id FROM files WHERE project_id = ?", (pid,))]
            if fids:
                _to_trash(con, fids, "projekt")
                moved += 1
    return moved


def _bulk_update(ids: list[int], status: str, tag: str) -> int:
    changed = 0
    with store.connect() as con:
        for pid in ids:
            row = con.execute("SELECT tags, status FROM projects WHERE id = ?", (pid,)).fetchone()
            if not row:
                continue
            new_status = row["status"] if status == "-" else status
            new_tags = _merge_tags(row["tags"], tag)
            if (new_status, new_tags) != (row["status"], row["tags"]):
                con.execute("UPDATE projects SET status = ?, tags = ?, updated = ? WHERE id = ?",
                            (new_status, new_tags, time.time(), pid))
                changed += 1
    return changed


@router.post("/bulk")
async def bulk_edit(request: Request):
    """Several projects from the overview: set status, add a tag or move to the trash."""
    form = await request.form()
    ids = list(dict.fromkeys(int(x) for x in form.getlist("pid") if str(x).isdigit()))
    target = _local_target(str(form.get("next") or "/"))
    sep = "&" if "?" in target else "?"
    if not ids:
        return RedirectResponse(target, status_code=303)
    if form.get("action") == "trash":
        _require_writable()
        moved = await run_in_threadpool(_bulk_trash, ids)
        return RedirectResponse(f"{target}{sep}bulk_trashed={moved}", status_code=303)
    status = str(form.get("status", "-"))
    tag = str(form.get("add_tag", "")).strip()
    if status != "-" and status not in STATUSES:
        raise HTTPException(400, _("Unbekannter Status"))
    changed = await run_in_threadpool(_bulk_update, ids, status, tag)
    return RedirectResponse(f"{target}{sep}bulk={changed}", status_code=303)


@router.post("/f/{fid}/move")
def move_file(fid: int, target: str = Form(...), new_name: str = Form("")):
    with store.connect() as con:
        row = con.execute("SELECT project_id FROM files WHERE id = ?", (fid,)).fetchone()
        if not row:
            raise HTTPException(404, _("Datei nicht gefunden"))
        if target == "neu":
            now = time.time()
            name = new_name.strip() or _("Neues Projekt")
            target_id = con.execute(
                "INSERT INTO projects (group_key, name, created, updated) VALUES (?, ?, ?, ?)",
                (f"manual:{now}", name, now, now),
            ).lastrowid
        else:
            try:
                target_id = int(target)
            except ValueError:
                raise HTTPException(400, _("Zielprojekt nicht gefunden")) from None
            if not con.execute("SELECT 1 FROM projects WHERE id = ?", (target_id,)).fetchone():
                raise HTTPException(404, _("Zielprojekt nicht gefunden"))
        con.execute("UPDATE files SET project_id = ?, pinned = 1 WHERE id = ?", (target_id, fid))
        old_id = row["project_id"]
        # Last file of its project: the project would disappear together with its notes, tags and status
        taken_over = (old_id not in (None, target_id) and not store.visible_files(con, old_id)
                      and store.absorb_project(con, old_id, target_id))
    return RedirectResponse(f"/p/{target_id}{'?absorbed=1' if taken_over else ''}", status_code=303)


MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "1024"))
GCODE_CHECK_BYTES = 4 * 1024 * 1024  # the first move only comes after the thumbnails, which can be large
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _library_writable() -> bool:
    return os.access(store.LIBRARY_DIR, os.W_OK)


def _clean_name(name: str) -> str:
    name = _BAD_CHARS.sub("_", Path(name or "").name).strip(" .")
    return name[:180]


def _library_folders() -> list[str]:
    try:
        return sorted((d.name for d in store.LIBRARY_DIR.iterdir()
                       if d.is_dir() and not d.name.startswith((".", "@"))), key=str.lower)
    except OSError:
        return []


def _save_upload(upload: UploadFile, folder: Path) -> tuple[str | None, str | None]:
    """Saves a file. Returns: (relative path, error message)."""
    name = _clean_name(upload.filename)
    if not store.is_library_file(name):
        return None, _("{name}: keine .3mf-, .gcode- oder .bgcode-Datei", name=upload.filename or _("Datei"))
    tmp = folder / f".upload-{uuid.uuid4().hex}.part"
    limit = MAX_UPLOAD_MB * 1024 * 1024
    written = 0
    try:
        with open(tmp, "wb") as out:
            while chunk := upload.file.read(1024 * 1024):
                written += len(chunk)
                if written > limit:
                    raise i18n.UserError("größer als {mb} MB", mb=MAX_UPLOAD_MB)
                out.write(chunk)
        if name.lower().endswith(".bgcode"):
            with open(tmp, "rb") as fh:
                if fh.read(4) != b"GCDE":
                    raise i18n.UserError("keine gültige G-Code-Datei")
        elif gcode_file.is_gcode(name):
            with open(tmp, "rb") as fh:
                head = fh.read(GCODE_CHECK_BYTES)
            if b"\0" in head or not re.search(rb"^G[0-3][ \t]", head, re.M):
                raise i18n.UserError("keine gültige G-Code-Datei")
        elif not zipfile.is_zipfile(tmp):
            raise i18n.UserError("keine gültige 3MF-Datei")
        else:
            with zipfile.ZipFile(tmp) as z:
                if not any(n.startswith(("Metadata/", "3D/")) for n in z.namelist()):
                    raise i18n.UserError("keine gültige 3MF-Datei")
        existing = folder / name
        if existing.exists() and filecmp.cmp(tmp, existing, shallow=False):
            raise i18n.UserError("ist bereits unverändert in der Bibliothek")
        target = store.unique_path(folder, name)
        os.replace(tmp, target)
        return target.relative_to(store.LIBRARY_DIR).as_posix(), None
    except Exception as exc:
        reason = exc.translated() if isinstance(exc, i18n.UserError) else str(exc)
        return None, f"{name}: {reason}"
    finally:
        if tmp.exists():
            tmp.unlink()


# --- Deleting and trash -----------------------------------------------------

def _require_writable() -> None:
    if not _library_writable():
        raise HTTPException(403, _("Bibliothek ist schreibgeschützt eingebunden"))


@router.post("/f/{fid}/delete")
def delete_file(fid: int):
    _require_writable()
    with store.connect() as con:
        row = con.execute("SELECT project_id FROM files WHERE id = ?", (fid,)).fetchone()
        if not row:
            raise HTTPException(404, _("Datei nicht gefunden"))
        entry = _to_trash(con, [fid], "datei")
        still_there = con.execute("SELECT 1 FROM projects WHERE id = ?", (row["project_id"],)).fetchone()
    if still_there:
        return RedirectResponse(f"/p/{row['project_id']}?deleted={entry}", status_code=303)
    return RedirectResponse(f"/?deleted={entry}", status_code=303)


@router.post("/p/{pid}/delete")
def delete_project(pid: int):
    _require_writable()
    with store.connect() as con:
        ids = [r["id"] for r in con.execute("SELECT id FROM files WHERE project_id = ?", (pid,))]
        if not ids:
            raise HTTPException(404, _("Projekt nicht gefunden"))
        entry = _to_trash(con, ids, "projekt")
    return RedirectResponse(f"/?deleted={entry}", status_code=303)


@router.get("/trash")
def trash_page(request: Request):
    return templates.TemplateResponse(request, "trash.html", {
        "entries": trash.entries(), "days": trash.TRASH_DAYS, "writable": _library_writable(),
    })


@router.post("/trash/{entry_id}/restore")
def trash_restore(entry_id: int):
    _require_writable()
    try:
        result = trash.restore(entry_id)
    except LookupError:
        raise HTTPException(404, _("Eintrag nicht gefunden")) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if result["project_id"]:
        return RedirectResponse(f"/p/{result['project_id']}?restored={result['restored']}", status_code=303)
    return RedirectResponse(f"/?restored={result['restored']}", status_code=303)


@router.post("/trash/{entry_id}/delete")
def trash_purge(entry_id: int):
    _require_writable()
    try:
        trash.purge(entry_id)
    except LookupError:
        raise HTTPException(404, _("Eintrag nicht gefunden")) from None
    return RedirectResponse("/trash?purged=1", status_code=303)


@router.post("/trash/empty")
def trash_purge_all():
    _require_writable()
    n = trash.purge_all()
    return RedirectResponse(f"/trash?purged={n}", status_code=303)


@router.get("/upload")
def upload_form(request: Request):
    return templates.TemplateResponse(request, "upload.html", {
        "writable": _library_writable(), "folders": _library_folders(),
        "errors": [], "max_mb": MAX_UPLOAD_MB,
    })


@router.post("/upload")
async def upload(request: Request, files: list[UploadFile] = File(...), folder: str = Form("")):
    if not _library_writable():
        raise HTTPException(403, _("Bibliothek ist schreibgeschützt eingebunden"))
    folder_name = _clean_name(folder)
    target_dir = store.LIBRARY_DIR / folder_name if folder_name else store.LIBRARY_DIR
    await run_in_threadpool(target_dir.mkdir, parents=True, exist_ok=True)

    saved, errors = [], []
    for f in files:
        rel, err = await run_in_threadpool(_save_upload, f, target_dir)
        if rel:
            saved.append(rel)
        if err:
            errors.append(err)

    if saved:
        await run_in_threadpool(store.scan, False, True)
    if errors or not saved:
        return templates.TemplateResponse(request, "upload.html", {
            "writable": True, "folders": _library_folders(), "errors": errors,
            "saved": len(saved), "max_mb": MAX_UPLOAD_MB,
        }, status_code=400 if not saved else 200)
    ids = store.project_ids_for(saved)
    if len(ids) == 1:
        return RedirectResponse(f"/p/{ids[0]}?uploaded={len(saved)}", status_code=303)
    return RedirectResponse(f"/?uploaded={len(saved)}", status_code=303)


@router.post("/printer-sync")
def printer_sync():
    printer_import.request_sync()
    return RedirectResponse("/?printers=1", status_code=303)


@router.post("/rescan")
def rescan(force: int = Form(0)):
    threading.Thread(target=store.scan, kwargs={"force": bool(force)}, daemon=True).start()
    return RedirectResponse("/", status_code=303)


@router.get("/thumb/{fid}/{kind}/{idx}")
def thumb(fid: int, kind: str, idx: int):
    if kind not in ("plate", "top"):
        raise HTTPException(404)
    path = (render.rendered(fid, idx, render.mode(), "iso" if kind == "plate" else "top")
            or store.THUMB_DIR / str(fid) / f"{kind}_{idx}.png")
    if not path.exists():
        raise HTTPException(404)
    with open(path, "rb") as fh:  # thumbnails from G-code can also be JPEG
        jpeg = fh.read(2) == b"\xff\xd8"
    return FileResponse(path, media_type="image/jpeg" if jpeg else "image/png", headers={"Cache-Control": "max-age=2592000"})


@router.get("/photo/{fid}/{name}")
def photo(fid: int, name: str):
    if not re.fullmatch(r"photo_\d+\.(webp|jpe?g|png)", name):
        raise HTTPException(404)
    path = store.THUMB_DIR / str(fid) / name
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path, headers={"Cache-Control": "max-age=86400"})


@router.get("/p/{pid}/download")
def download_project(pid: int):
    """All files of a project as ZIP, plus a text file with status, tags, source and notes."""
    with store.connect() as con:
        project = con.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
        rows = con.execute("SELECT path FROM files WHERE project_id = ? AND missing = 0 ORDER BY path",
                           (pid,)).fetchall()
    if not project or not rows:
        raise HTTPException(404, _("Projekt nicht gefunden"))
    root = store.LIBRARY_DIR.resolve()
    fd, name = tempfile.mkstemp(suffix=".zip", prefix="plateshelf-project-")
    os.close(fd)
    target = Path(name)
    used: set[str] = set()
    try:
        # Sliced files are already compressed: only store, do not compress again
        with zipfile.ZipFile(target, "w", zipfile.ZIP_STORED) as z:
            for row in rows:
                path = (store.LIBRARY_DIR / row["path"]).resolve()
                if not path.is_relative_to(root) or not path.is_file():
                    continue
                arcname = path.name
                n = 2
                while arcname.lower() in used:  # same names from different folders
                    arcname = f"{path.stem} ({n}){path.suffix}"
                    n += 1
                used.add(arcname.lower())
                z.write(path, arcname)
            info = [f"{_('Projekt')}: {project['name']}"]
            if project["status"]:
                info.append(f"{_('Status')}: {_(STATUSES.get(project['status'], project['status']))}")
            if project["tags"]:
                info.append(f"{_('Tags')}: {project['tags']}")
            if project["source_url"]:
                info.append(f"{_('Quelle')}: {project['source_url']}")
            if project["notes"]:
                info += ["", project["notes"]]
            z.writestr(f"{_('Projekt')}.txt", "\n".join(info) + "\n", compress_type=zipfile.ZIP_DEFLATED)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    filename = _clean_name(project["name"]) or "PlateShelf"
    return FileResponse(target, filename=f"{filename}.zip", media_type="application/zip",
                        background=BackgroundTask(target.unlink))


@router.get("/f/{fid}/download")
def download(fid: int):
    with store.connect() as con:
        row = con.execute("SELECT path FROM files WHERE id = ?", (fid,)).fetchone()
    if not row:
        raise HTTPException(404)
    path = (store.LIBRARY_DIR / row["path"]).resolve()
    if not path.is_relative_to(store.LIBRARY_DIR.resolve()) or not path.exists():
        raise HTTPException(404)
    return FileResponse(path, filename=path.name, media_type="application/octet-stream")
