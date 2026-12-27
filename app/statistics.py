# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Schnuecks
"""Statistics from the print history: prints, filament and costs of the last twelve months.

Filament and costs only count finished prints. They are based on the data from the
printed file (weight and filaments of the sliced plates); electricity is calculated
from the actual print duration where the printer reports it, otherwise from the
planned print time.
"""
from __future__ import annotations

import colorsys
import json
import re
import time
from collections import defaultdict

from . import print_history, printer_import, store

MONTHS = 12
DAYS_SHORT = 30
RANGES = ("30d", "12m", "year", "all")
_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")

FAMILY_SWATCH = {
    "Schwarz": "#1F2328",
    "Weiß": "#F4F5F7",
    "Grau": "#8B949E",
    "Rot": "#D94038",
    "Orange": "#F07A28",
    "Gelb": "#E6B800",
    "Braun": "#7C5638",
    "Grün": "#3A944C",
    "Türkis": "#2BA8A4",
    "Blau": "#3B82D6",
    "Violett": "#7E57C2",
    "Rosa": "#E0639F",
    "Unbekannt": "#7A828C",
}


def normalize_color(value: str | None) -> str:
    """Normalise #RGB, #RRGGBB or #RRGGBBAA to uppercase #RRGGBB, or '' if missing/invalid."""
    m = _HEX_RE.match((value or "").strip())
    if not m:
        return ""
    raw = m.group(1).upper()
    if len(raw) == 3:
        raw = "".join(c * 2 for c in raw)
    return f"#{raw[:6]}"


def color_family(hex_color: str) -> str:
    """Group a normalised #RRGGBB colour into a coarse colour family (German key for gettext)."""
    col = normalize_color(hex_color)
    if not col:
        return "Unbekannt"
    r, g, b = (int(col[i:i + 2], 16) / 255.0 for i in (1, 3, 5))
    h_unit, lightness, sat = colorsys.rgb_to_hls(r, g, b)
    if lightness < 0.14:
        return "Schwarz"
    if lightness > 0.95 or (lightness > 0.89 and sat < 0.22):
        return "Weiß"
    if sat < 0.18:
        return "Grau"
    h = h_unit * 360.0
    if 15.0 <= h < 45.0 and (lightness < 0.45 or (lightness < 0.65 and sat < 0.55)):
        return "Braun"
    if h < 15.0 or h >= 345.0:
        return "Rosa" if lightness > 0.68 else "Rot"
    if h < 42.0:
        return "Orange"
    if h < 68.0:
        return "Gelb"
    if h < 162.0:
        return "Grün"
    if h < 198.0:
        return "Türkis"
    if h < 258.0:
        return "Blau"
    if h < 305.0:
        return "Violett"
    return "Rosa"


def _month_keys(now: float) -> list[str]:
    t = time.localtime(now)
    year, month = t.tm_year, t.tm_mon
    keys = []
    for _ in range(MONTHS):
        keys.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return keys[::-1]


def _month_span(start_ts: float, end_ts: float) -> list[str]:
    ts = time.localtime(start_ts)
    te = time.localtime(end_ts)
    y, m = ts.tm_year, ts.tm_mon
    ey, em = te.tm_year, te.tm_mon
    keys = []
    while (y, m) <= (ey, em):
        keys.append(f"{y:04d}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return keys


def _day_keys(now: float, count: int = DAYS_SHORT) -> tuple[list[str], float]:
    today = time.localtime(now)
    today_midnight = time.mktime((today.tm_year, today.tm_mon, today.tm_mday, 0, 0, 0, 0, 0, -1))
    # Step via midday timestamps to avoid DST 23h/25h drift
    keys = []
    for offset in range(count - 1, -1, -1):
        t = time.localtime(today_midnight - offset * 86400 + 43200)
        keys.append(f"{t.tm_year:04d}-{t.tm_mon:02d}-{t.tm_mday:02d}")
    t0 = time.mktime(time.strptime(keys[0], "%Y-%m-%d"))
    return keys, t0


def _file_facts(con, settings: dict) -> dict[str, dict]:
    """Per file (and per sliced plate): weight, filaments, material costs and planned time."""
    facts: dict[str, dict] = {}
    rules = store.price_rules(settings)
    labels = printer_import.printer_labels(con)
    for r in con.execute(
            """SELECT f.path, f.printer, p.idx, p.weight_g, p.cost, p.prediction_s, p.filaments_json
               FROM plates p JOIN files f ON f.id = p.file_id WHERE p.sliced = 1"""):
        printer = labels.get(r["path"], r["printer"])
        fils = json.loads(r["filaments_json"] or "[]")
        cost = store.material_cost(settings, fils, rules)
        plate_fact = {"printer": printer, "weight_g": r["weight_g"] or 0.0, "cost": cost,
                      "prediction_s": r["prediction_s"] or 0, "filaments": fils}
        fact = facts.setdefault(r["path"], {"printer": printer, "weight_g": 0.0, "cost": None,
                                            "prediction_s": 0, "filaments": [], "plates": {}})
        fact["plates"][r["idx"]] = plate_fact
        fact["weight_g"] += plate_fact["weight_g"]
        fact["prediction_s"] += plate_fact["prediction_s"]
        if cost is not None:
            fact["cost"] = (fact["cost"] or 0) + cost
        fact["filaments"] += fils
    return facts


def _actual_filaments(planned_list: list[dict], actual: list[dict]) -> list[dict]:
    """Combine actual material/colour reported by the printer with planned weights per slot."""
    planned = {f.get("slot"): f for f in planned_list}
    out = []
    for f in actual:
        orig = planned.get(f.get("slot")) or {}
        same_type = (f.get("type") or "").upper() == (orig.get("type") or "").upper()
        out.append({**f, "used_g": orig.get("used_g") or 0.0,
                    "cost_per_kg": orig.get("cost_per_kg") if same_type else None})
    return out


def compute(now: float | None = None, range_key: str = "12m") -> dict:
    now = now or time.time()
    range_key = range_key if range_key in RANGES else "12m"
    granularity = "day" if range_key == "30d" else "month"
    materials: dict[str, float] = defaultdict(float)
    colors: dict[str, dict] = {}
    printers: dict[str, dict] = {}
    totals = {"completed": 0, "failed": 0, "hours": 0.0, "filament_g": 0.0, "cost": 0.0, "has_cost": False}

    with store.connect() as con:
        settings = store.get_settings(con)
        rules = store.price_rules(settings)
        facts = _file_facts(con, settings)
        if range_key == "30d":
            keys, t0 = _day_keys(now, DAYS_SHORT)
        elif range_key == "year":
            t_now = time.localtime(now)
            t0 = time.mktime((t_now.tm_year, 1, 1, 0, 0, 0, 0, 0, -1))
            keys = _month_span(t0, now)
        elif range_key == "all":
            t0 = 0.0
            first = con.execute(
                """SELECT MIN(started) FROM print_jobs
                   WHERE hidden = 0 AND status IN ('completed', 'cancelled', 'failed') AND started IS NOT NULL"""
            ).fetchone()[0]
            keys = _month_span(min(first, now) if first else now, now)
        else:
            keys = _month_keys(now)
            t0 = time.mktime(time.strptime(keys[0] + "-01", "%Y-%m-%d"))
        jobs = con.execute(
            """SELECT printer_name, local_path, status, started, ended, duration_s, plate, filaments_json
               FROM print_jobs
               WHERE hidden = 0 AND status IN ('completed', 'cancelled', 'failed') AND started >= ?""",
            (t0,)).fetchall()

    months = {k: {"key": k, "completed": 0, "failed": 0, "cost": 0.0, "filament_g": 0.0} for k in keys}
    key_fmt = "%Y-%m-%d" if granularity == "day" else "%Y-%m"

    for j in jobs:
        month = months.get(time.strftime(key_fmt, time.localtime(j["started"])))
        if month is None:
            continue
        per_printer = printers.setdefault(j["printer_name"] or "?", {"name": j["printer_name"] or "?",
                                                                    "completed": 0, "failed": 0})
        if j["status"] != "completed":
            month["failed"] += 1
            per_printer["failed"] += 1
            totals["failed"] += 1
            continue
        month["completed"] += 1
        per_printer["completed"] += 1
        totals["completed"] += 1
        duration = j["duration_s"] or ((j["ended"] - j["started"]) if j["ended"] and j["started"] else 0)
        file_fact = facts.get(j["local_path"] or "")
        fact = (file_fact["plates"].get(j["plate"]) or file_fact) if file_fact else None
        if not duration and fact:
            duration = fact["prediction_s"]
        totals["hours"] += duration / 3600
        if not fact:
            continue
        actual = print_history.job_filaments(dict(j))
        if actual:
            fils = _actual_filaments(fact["filaments"], actual)
            mat_cost = store.material_cost(settings, fils, rules)
            weight_g = sum(f["used_g"] for f in fils) or fact["weight_g"]
        else:
            fils = fact["filaments"]
            mat_cost = fact["cost"]
            weight_g = fact["weight_g"]
        watts = store.printer_watts(settings, fact["printer"])
        cost = (mat_cost or 0) + duration / 3600 * watts / 1000 * settings["strompreis"]
        month["cost"] += cost
        month["filament_g"] += weight_g
        totals["cost"] += cost
        totals["filament_g"] += weight_g
        totals["has_cost"] = True
        for f in fils:
            used = f.get("used_g") or 0
            mat = f.get("type") or "?"
            materials[mat] += used
            if used > 0:
                col = normalize_color(f.get("color"))
                entry = colors.setdefault(col, {"grams": 0.0, "materials": set()})
                entry["grams"] += used
                if mat != "?":
                    entry["materials"].add(mat)

    month_list = [months[k] for k in keys]
    for m in month_list:
        parts = m["key"].split("-")
        m["year"], m["month"] = int(parts[0]), int(parts[1])
        if len(parts) == 3:
            m["day"] = int(parts[2])
    printer_list = sorted(printers.values(), key=lambda p: -(p["completed"] + p["failed"]))
    for p in printer_list:
        p["total"] = p["completed"] + p["failed"]
        p["rate"] = p["completed"] / p["total"] * 100 if p["total"] else 0
    material_list = sorted(({"name": k, "grams": v} for k, v in materials.items() if v > 0), key=lambda m: -m["grams"])
    color_list = sorted(
        ({"color": col, "family": color_family(col), "grams": d["grams"], "materials": sorted(d["materials"])}
         for col, d in colors.items() if d["grams"] > 0),
        key=lambda c: -c["grams"],
    )
    fam_totals: dict[str, dict] = {}
    for c in color_list:
        fam = fam_totals.setdefault(c["family"], {"family": c["family"], "color": FAMILY_SWATCH[c["family"]],
                                                  "grams": 0.0, "shades": 0})
        fam["grams"] += c["grams"]
        fam["shades"] += 1
    family_list = sorted(fam_totals.values(), key=lambda f: -f["grams"])
    return {
        "range": range_key,
        "granularity": granularity,
        "months": month_list,
        "max_prints": max((m["completed"] + m["failed"] for m in month_list), default=0),
        "max_cost": max((m["cost"] for m in month_list), default=0),
        "materials": material_list,
        "max_material": material_list[0]["grams"] if material_list else 0,
        "colors": color_list,
        "max_color": color_list[0]["grams"] if color_list else 0,
        "color_families": family_list,
        "max_color_family": family_list[0]["grams"] if family_list else 0,
        "printers": printer_list,
        "totals": totals,
    }
