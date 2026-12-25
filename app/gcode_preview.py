# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Schnuecks
"""Converts a plate's G-code (from .gcode.3mf, .gcode or .bgcode) into a compact preview for the 3D viewer.

Output per plate (cached under DATA_DIR/preview/):
  <fid>_<plate>.json   layer heights, filaments, line types, value ranges and
                       where each layer starts in the G-code file (share 0..1 of
                       its size, to show a running print at the printer's progress)
  <fid>_<plate>.bin.gz points as Uint16 (x, y in 0.01 mm, shifted by 100 mm),
                       the table of paths (Uint32) and four metrics per point
                       (Uint16) for the path segment ending at that point:
                       speed, volumetric flow, fan, nozzle temperature;
                       then travel moves (Uint16: x1, y1, x2, y2, layer) and
                       retractions (Uint16: x, y, layer)

Only extrusion moves are kept, travel moves are dropped. Nearly straight
point sequences are merged so that even 100 MB of G-code stays smooth in
the browser.
"""
from __future__ import annotations

import gzip
import io
import itertools
import json
import math
import re
import threading
import time
import zipfile
from array import array
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from . import bgcode, gcode_file
from .i18n import UserError
from .parser import read_member

MAX_PLATE_GCODE = 4 * 1024 ** 3  # unpacked size of one plate's G-code in a 3MF

VERSION = 6
OFFSET_MM = 100.0
SCALE = 100.0  # 0.01 mm
# Metrics per point: name, factor for storage as Uint16, unit
METRICS = (("speed", 10, "mm/s"), ("flow", 100, "mm³/s"), ("fan", 1, "%"), ("temp", 1, "°C"))
DEFAULT_DIAMETER = 1.75

FEATURES = {
    "Outer wall": "Außenwand",
    "Inner wall": "Innenwand",
    "Overhang wall": "Überhangwand",
    "Sparse infill": "Infill",
    "Internal solid infill": "Massives Infill",
    "Top surface": "Oberfläche",
    "Bottom surface": "Unterseite",
    "Bridge": "Brücke",
    "Gap infill": "Lückenfüllung",
    "Floating vertical shell": "Schwebende Hülle",
    "Support": "Stützen",
    "Support interface": "Stützen-Kontakt",
    "Support transition": "Stützen-Übergang",
    "Prime tower": "Reinigungsturm",
    "Brim": "Brim",
    "Skirt": "Skirt",
    "Ironing": "Glätten",
    # PrusaSlicer, SuperSlicer and OrcaSlicer for printers from other manufacturers
    "External perimeter": "Außenwand",
    "Perimeter": "Innenwand",
    "Overhang perimeter": "Überhangwand",
    "Internal infill": "Infill",
    "Solid infill": "Massives Infill",
    "Top solid infill": "Oberfläche",
    "Bottom solid infill": "Unterseite",
    "Bridge infill": "Brücke",
    "Internal bridge infill": "Brücke",
    "Gap fill": "Lückenfüllung",
    "Skirt/Brim": "Brim",
    "Support material": "Stützen",
    "Support material interface": "Stützen-Kontakt",
    "Wipe tower": "Reinigungsturm",
    "Internal Bridge": "Brücke",
    # Cura
    "WALL-OUTER": "Außenwand",
    "WALL-INNER": "Innenwand",
    "FILL": "Infill",
    "SKIN": "Oberfläche",
    "SUPPORT": "Stützen",
    "SUPPORT-INTERFACE": "Stützen-Kontakt",
    "SKIRT": "Brim",
    "PRIME-TOWER": "Reinigungsturm",
}
OTHER = "Sonstiges"
# The same names without spaces and ignoring case, in case an encoder changes them
_FEATURES_LOOSE = {k.replace(" ", "").lower(): v for k, v in FEATURES.items()}
# Words of a G-code command without spaces, as MeatPack stores them: "G1X10Y5E.4"
_WORD = re.compile(r"[A-Z][^A-Z\s]*")
_MWORD = re.compile(r"([A-Z])\s*(-?\d*\.?\d+)")
LAYER_MARKS = ("; CHANGE_LAYER", ";LAYER_CHANGE", ";LAYER:")

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
MAX_WORKERS = 2
ERROR_TTL = 30.0  # failed previews may be retried after this many seconds
_executor = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="preview")


class _CappedStream:
    """Caps decompressed bytes read from a ZIP stream, even if the header size lies."""

    def __init__(self, fh, limit: int):
        self.fh, self.left = fh, limit

    def read(self, n: int = -1) -> bytes:
        data = self.fh.read(self.left + 1 if n is None or n < 0 else min(n, self.left + 1))
        self.left -= len(data)
        if self.left < 0:
            raise UserError("Der G-Code dieser Platte ist zu groß für die 3D-Vorschau.")
        return data

    read1 = read

    def tell(self) -> int:
        return self.fh.tell()

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def writable(self) -> bool:
        return False

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.fh.close()

    @property
    def closed(self) -> bool:
        return self.fh.closed


def _tolerance(gcode_bytes: int) -> float:
    """Simplification tolerance in mm, depending on size."""
    if gcode_bytes < 15e6:
        return 0.01
    if gcode_bytes < 60e6:
        return 0.03
    return 0.05


def _params(parts):
    out = {}
    for p in parts:
        if len(p) > 1:
            try:
                out[p[0]] = float(p[1:])
            except ValueError:
                pass
    return out


def _mparams(line: str) -> dict[str, float]:
    """Values of an M command, with or without spaces ("M106 S255", "M106S255")."""
    words = _MWORD.findall(line.partition(";")[0])
    return {k: float(v) for k, v in words[1:]}


def _diameters(z: zipfile.ZipFile) -> dict[int, float]:
    """Filament diameter per tool from the project settings (otherwise 1.75 mm)."""
    try:
        settings = json.loads(read_member(z, "Metadata/project_settings.config"))
        values = settings.get("filament_diameter") or []
        values = values if isinstance(values, list) else str(values).split(",")
        return {i: float(v) for i, v in enumerate(values) if float(v) > 0}
    except (KeyError, ValueError, TypeError):
        return {}


def _metrics(feed, de, x, y, nx, ny, p, code, fan, temp, diameter) -> tuple[int, int, int, int]:
    """Metrics of a path segment in stored form (see METRICS)."""
    speed = feed / 60.0
    if code == "G1":
        length = math.hypot(nx - x, ny - y)
    else:  # arc: length via the angle
        cx, cy = x + p.get("I", 0.0), y + p.get("J", 0.0)
        r = math.hypot(x - cx, y - cy)
        a = abs(math.atan2(ny - cy, nx - cx) - math.atan2(y - cy, x - cx))
        length = max(r * a, math.hypot(nx - x, ny - y))
    area = math.pi * diameter * diameter / 4
    flow = de * area / length * speed if length > 1e-6 else 0.0
    return (min(65535, round(speed * 10)), min(65535, round(flow * 100)), fan, temp)


def _ranges(mets: array) -> dict:
    """Typical value range per metric (1st to 99th percentile), in real units."""
    out = {}
    for i, (key, factor, unit) in enumerate(METRICS):
        values = sorted(mets[i::4][::max(1, len(mets) // 4 // 20000)])  # a sample is enough
        if not values:
            out[key] = {"min": 0, "max": 0, "unit": unit, "scale": factor}
            continue
        lo = values[int(len(values) * 0.01)]
        hi = values[min(len(values) - 1, int(len(values) * 0.99))]
        out[key] = {"min": lo / factor, "max": max(hi, lo) / factor, "unit": unit, "scale": factor}
    return out


@contextmanager
def _open_gcode(path: Path, plate: int):
    """G-code line by line: (lines, size, filament diameter per tool, progress 0..1)."""
    if bgcode.is_bgcode(path.name):
        done = [0.0]
        lines = bgcode.gcode_lines(path, progress=lambda v: done.__setitem__(0, v))
        yield lines, path.stat().st_size, gcode_file.diameters(path), lambda: done[0]
        return
    if gcode_file.is_gcode(path.name):
        size = path.stat().st_size or 1
        with open(path, "rb") as raw:
            yield (io.TextIOWrapper(raw, encoding="utf-8", errors="replace"), size, gcode_file.diameters(path),
                   lambda: raw.tell() / size)
        return
    with zipfile.ZipFile(path) as z:
        name = f"Metadata/plate_{plate}.gcode"
        size = z.getinfo(name).file_size or 1
        if size > MAX_PLATE_GCODE:  # zipfile reads no further than this, but a bomb could claim terabytes
            raise UserError("Der G-Code dieser Platte ist zu groß für die 3D-Vorschau.")
        with z.open(name) as raw:
            capped = _CappedStream(raw, MAX_PLATE_GCODE)
            yield (io.TextIOWrapper(capped, encoding="utf-8", errors="replace"), size, _diameters(z),
                   lambda: raw.tell() / size)


def convert(src_path: Path, plate: int, out_base: Path, progress: dict | None = None) -> dict:
    progress = progress if progress is not None else {}
    with _open_gcode(Path(src_path), plate) as (lines, total, diameters, position):
        tol = _tolerance(total)
        tol2 = tol * tol

        pts = array("H")          # x, y alternating
        mets = array("H")         # speed, volumetric flow, fan, temperature per point
        travels = array("H")      # travel moves: x1, y1, x2, y2, layer
        retracts = array("H")     # retractions: x, y, layer
        retracted = False         # several consecutive retract commands count once
        polys = array("I")        # start, count, layer, tool, line type (5 values each)
        layer_z: list[float] = []
        layer_pos: list[float] = []  # position in the file (share 0..1) where each layer starts
        end_pos = 0.0                # ... and where the last path ends
        feature_names: list[str] = []
        feature_idx: dict[str, int] = {}
        tools_used: set[int] = set()

        x = y = zpos = 0.0
        rel_xyz = False
        rel_e = True
        e_abs = 0.0
        tool = 0
        feed = 0.0       # mm/min
        fan = 0          # percent
        temp = 0         # °C
        met = (0, 0, 0, 0)  # metrics of the current path segment (stored form)
        feat = -1
        layer = -1
        layer_used = False  # extrusion in the current layer, otherwise a layer change is a duplicate
        # Without layer markers (e.g. MeatPack without comments) every new print height counts as a layer
        head = list(itertools.islice(lines, 50_000))
        markers = any(line.startswith(LAYER_MARKS) for line in head)
        lines = itertools.chain(head, lines)
        # The look-ahead has already read the first lines: positions there come from the line lengths
        head_start = list(itertools.accumulate((len(line.encode()) for line in head), initial=0))
        exact_head = not bgcode.is_bgcode(Path(src_path).name)

        def pos_at(n: int) -> float:
            if exact_head and n < len(head):
                return min(1.0, head_start[n] / total)
            try:
                return min(1.0, position())
            except ValueError:  # the last path is closed after the file has been read
                return 1.0

        n_line = 0
        z_known = False     # layer height from a comment instead of from the Z move
        cur_start = -1  # point index of the current path, -1 = none open
        # Last two points of the open path (for simplification), in mm
        ax = ay = bx = by = 0.0
        cur_n = 0
        minx = miny = 1e9
        maxx = maxy = -1e9

        def feature_id(label: str) -> int:
            label = FEATURES.get(label) or _FEATURES_LOOSE.get(label.replace(" ", "").lower(), OTHER)
            if label not in feature_idx:
                feature_idx[label] = len(feature_names)
                feature_names.append(label)
            return feature_idx[label]

        def close():
            nonlocal cur_start, cur_n, end_pos
            if cur_start >= 0 and cur_n >= 2:
                polys.extend((cur_start, cur_n, layer, tool, feat if feat >= 0 else feature_id("")))
                end_pos = pos_at(n_line)
            elif cur_start >= 0:
                del pts[cur_start * 2:]
                del mets[cur_start * 4:]
            cur_start = -1
            cur_n = 0

        append = pts.append

        def q(v):
            i = int((v + OFFSET_MM) * SCALE + 0.5)
            return 0 if i < 0 else (65535 if i > 65535 else i)

        def put(px, py):
            append(q(px))
            append(q(py))
            mets.extend(met)

        def extrude_to(nx, ny):
            nonlocal cur_start, cur_n, ax, ay, bx, by, minx, miny, maxx, maxy
            if cur_start < 0:
                cur_start = len(pts) // 2
                put(x, y)  # start point carries the values of the first path segment
                cur_n = 1
                ax, ay, bx, by = x, y, x, y
            # Merge only with equal metrics, otherwise changes would be lost
            if cur_n >= 3 and tuple(mets[-4:]) == met:
                # Does the last point b lie almost on the line a -> new? Then replace it.
                dx, dy = nx - ax, ny - ay
                ll = dx * dx + dy * dy
                if ll > 1e-12:
                    cross = (bx - ax) * dy - (by - ay) * dx
                    dot = (bx - ax) * dx + (by - ay) * dy
                    if cross * cross <= tol2 * ll and 0 <= dot <= ll:
                        pts[-2] = q(nx)  # replace the last point instead of appending
                        pts[-1] = q(ny)
                        bx, by = nx, ny
                        return
            put(nx, ny)
            cur_n += 1
            ax, ay, bx, by = bx, by, nx, ny
            if nx < minx: minx = nx  # noqa: E701  (hot loop, deliberately terse)
            if nx > maxx: maxx = nx  # noqa: E701
            if ny < miny: miny = ny  # noqa: E701
            if ny > maxy: maxy = ny  # noqa: E701

        for n_line, line in enumerate(lines):
            if n_line % 200_000 == 0:
                progress["value"] = min(0.99, position())
            if not line:
                continue
            c0 = line[0]
            if c0 == " " or c0 == "\t":
                # Indented commands, e.g. the first filament selection in Bambu's P2S start G-code
                line = line.lstrip()
                if not line:
                    continue
                c0 = line[0]
            if c0 == ";":
                # Bambu/Orca: "; FEATURE:", Prusa/Orca/Cura: ";TYPE:"
                if line.startswith(("; FEATURE:", ";TYPE:")):
                    close()
                    feat = feature_id(line.partition(":")[2].strip())
                elif line.startswith(LAYER_MARKS):
                    close()
                    if layer < 0 or layer_used:  # Orca writes two markers per change
                        layer += 1
                        layer_z.append(zpos)
                        layer_pos.append(pos_at(n_line))
                        layer_used = z_known = False
                elif line.startswith(("; Z_HEIGHT:", ";Z:")) and layer >= 0:
                    try:
                        layer_z[layer] = float(line.partition(":")[2].strip().replace(",", "."))
                        z_known = True
                    except ValueError:
                        pass
                continue
            if c0 == "G":
                if ";" in line:
                    line = line.partition(";")[0]
                parts = line.split()
                if len(parts[0]) > 3:  # stored without spaces
                    parts = _WORD.findall(line)
                code = parts[0]
                if code in ("G1", "G0", "G2", "G3"):
                    p = {}
                    for tok in parts[1:]:
                        try:
                            p[tok[0]] = float(tok[1:])
                        except ValueError:
                            pass
                    nx = p.get("X", 0.0 if rel_xyz else x)
                    ny = p.get("Y", 0.0 if rel_xyz else y)
                    if rel_xyz:
                        nx, ny = x + nx, y + ny
                        if "Z" in p:
                            zpos += p["Z"]
                    elif "Z" in p:
                        zpos = p["Z"]
                    de = 0.0
                    if "E" in p:
                        if rel_e:
                            de = p["E"]
                        else:
                            de, e_abs = p["E"] - e_abs, p["E"]
                    if "F" in p:
                        feed = p["F"]
                    moved = nx != x or ny != y
                    if layer >= 0 and de < 0 and not retracted:
                        retracts.extend((q(x), q(y), min(layer, 65535)))
                        retracted = True
                    elif de > 0:
                        retracted = False
                    if layer >= 0 and moved and (de <= 0 or code == "G0"):
                        travels.extend((q(x), q(y), q(nx), q(ny), min(layer, 65535)))
                    if not markers and de > 0 and moved and code != "G0" and (
                            layer < 0 or zpos > layer_z[layer] + 1e-6):
                        close()  # G-code without layer markers: new height, new layer
                        layer += 1
                        layer_z.append(zpos)
                        layer_pos.append(pos_at(n_line))
                        layer_used, z_known = False, True
                    if layer >= 0 and de > 0 and moved and code != "G0":
                        if not layer_used:
                            layer_used = True
                            if not z_known:  # Cura: height only with the first move
                                layer_z[layer] = zpos
                        met = _metrics(feed, de, x, y, nx, ny, p, code, fan, temp,
                                       diameters.get(tool, DEFAULT_DIAMETER))
                        if code == "G1":
                            extrude_to(nx, ny)
                        else:
                            # Split the arc into line segments
                            cx, cy = x + p.get("I", 0.0), y + p.get("J", 0.0)
                            r = math.hypot(x - cx, y - cy)
                            a0 = math.atan2(y - cy, x - cx)
                            a1 = math.atan2(ny - cy, nx - cx)
                            if code == "G2":  # clockwise
                                if a1 >= a0:
                                    a1 -= 2 * math.pi
                            elif a1 <= a0:
                                a1 += 2 * math.pi
                            seg = max(2, min(64, int(abs(a1 - a0) * max(r, 0.1) / 0.3) + 1))
                            for i in range(1, seg):
                                a = a0 + (a1 - a0) * i / seg
                                extrude_to(cx + r * math.cos(a), cy + r * math.sin(a))
                            extrude_to(nx, ny)
                    elif moved or "Z" in p:
                        close()
                    x, y = nx, ny
                elif code == "G90":
                    rel_xyz = False
                elif code == "G91":
                    rel_xyz = True
                elif code == "G10" and layer >= 0 and not retracted:  # firmware retraction
                    retracts.extend((q(x), q(y), min(layer, 65535)))
                    retracted = True
                elif code == "G92":
                    p = _params(parts[1:])
                    if "E" in p:
                        e_abs = p["E"]
                continue
            if c0 == "M":
                if line.startswith(("M106", "M107")):
                    mp = _mparams(line)
                    # Part cooling fan: without P, P0 or P1 (Bambu); P2/P3 are auxiliary and chamber fans
                    if mp.get("P", 1) in (0, 1):
                        fan = 0 if line.startswith("M107") else round(max(0.0, min(255.0, mp.get("S", 255))) / 2.55)
                elif line.startswith(("M104", "M109")):
                    mp = _mparams(line)
                    if "S" in mp and mp["S"] > 0:
                        temp = round(mp["S"])
                elif line.startswith("M620 S"):
                    # Bambu selects the AMS filament with "M620 S<n>A"
                    num = line[6:].split("A", 1)[0].strip()
                    if num.isdigit() and int(num) < 32:
                        close()
                        tool = int(num)
                        tools_used.add(tool)
                elif line.startswith("M83"):
                    rel_e = True
                elif line.startswith("M82"):
                    rel_e = False
                continue
            if c0 == "T":
                try:
                    t = int(line[1:].split()[0])
                except (ValueError, IndexError):
                    continue
                if t < 32:
                    close()
                    tool = t
                    tools_used.add(t)
        close()

    if not polys:
        raise UserError("Keine Druckbahnen im G-Code gefunden")

    meta = {
        "version": VERSION,
        "offset": OFFSET_MM,
        "scale": SCALE,
        "tolerance": tol,
        "layers": layer_z,
        "layer_pos": [round(v, 6) for v in layer_pos] + [round(max(end_pos, layer_pos[-1] if layer_pos else 0), 6)],
        "features": feature_names,
        "tools": sorted(tools_used),
        "bbox": [minx, miny, maxx, maxy, max(layer_z) if layer_z else 0],
        "points": len(pts) // 2,
        "polys": len(polys) // 5,
        "metrics": _ranges(mets),
        "travels": len(travels) // 5,
        "retracts": len(retracts) // 3,
    }
    out_base.parent.mkdir(parents=True, exist_ok=True)
    tmp_bin = out_base.with_suffix(".bin.gz.tmp")
    with gzip.open(tmp_bin, "wb", compresslevel=5) as fh:
        fh.write(pts.tobytes())  # little endian on all common platforms
        if len(pts) % 2:  # align the Uint32 block to 4 bytes
            fh.write(b"\x00\x00")
        fh.write(polys.tobytes())
        fh.write(mets.tobytes())
        fh.write(travels.tobytes())
        fh.write(retracts.tobytes())
    tmp_json = out_base.with_suffix(".json.tmp")
    tmp_json.write_text(json.dumps(meta, separators=(",", ":")))
    tmp_bin.replace(out_base.with_suffix(".bin.gz"))
    tmp_json.replace(out_base.with_suffix(".json"))  # JSON last: serves as the "done" marker
    return meta


def _is_current(out_base: Path) -> bool:
    meta_path = out_base.with_suffix(".json")
    if not meta_path.exists():
        return False
    try:
        with open(meta_path, "rb") as fh:
            head = fh.read(40).decode("ascii", "ignore")
        return f'"version":{VERSION}' in head
    except OSError:
        return False


def _run_job(key, job, src_path, plate, out_base):
    try:
        convert(src_path, plate, out_base, job)
        job["state"] = "ready"
        fid, _sep, idx = out_base.name.partition("_")
        if fid.isdigit() and idx.isdigit():  # draw the preview image right away too (call from the viewer)
            from . import render
            render.ensure(int(fid), int(idx))
    except Exception as exc:  # noqa: BLE001
        job.update(state="error", error=str(exc), at=time.monotonic())
    finally:
        if job["state"] == "ready":
            with _jobs_lock:
                _jobs.pop(key, None)


def status(src_path: Path, plate: int, out_base: Path, background: bool = True, retry: bool = True) -> dict:
    """Returns the state and starts the processing if needed.

    background=False blocks until the preview is ready (for precomputation). retry=False leaves a
    failed preview alone until the file changes (see forget) or someone opens it in the viewer.
    """
    if _is_current(out_base):
        return {"state": "ready"}
    key = str(out_base)
    run_here = False
    now = time.monotonic()
    with _jobs_lock:
        job = _jobs.get(key)
        if retry and job is not None and job["state"] == "error" and now - job.get("at", 0.0) >= ERROR_TTL:
            _jobs.pop(key, None)
            job = None
        if job is None:
            job = {"state": "building", "value": 0.0}
            _jobs[key] = job
            if background:
                _executor.submit(_run_job, key, job, src_path, plate, out_base)
            else:
                run_here = True
    if run_here:
        _run_job(key, job, src_path, plate, out_base)
    return {"state": job["state"], "progress": round(job.get("value", 0), 3), "error": job.get("error")}


def forget(preview_dir: Path, fid: int) -> None:
    """Forgets running or failed processing of a deleted file."""
    prefix = str(preview_dir / f"{fid}_")
    with _jobs_lock:
        for key in [k for k in _jobs if k.startswith(prefix)]:
            _jobs.pop(key, None)
