# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Schnuecks
"""Shared by all pages: templates, formatting, version and request helpers."""
from __future__ import annotations

import os
import time
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Request
from fastapi.templating import Jinja2Templates

from . import auth, i18n, oidc, passkeys, print_history, store
from .i18n import fmt_date, fmt_money, fmt_num, fmt_printer_date, gettext as _, ngettext

BASE = Path(__file__).parent
def _app_version() -> str:
    """Version from the image: the tag for releases (v0.2.0 -> 0.2.0), otherwise dev-<commit>."""
    v = os.environ.get("APP_VERSION", "").strip() or "dev"
    if v.startswith("dev-"):
        return v[:11]  # dev- plus 7 characters of the commit hash, as on GitHub
    return v.removeprefix("v")


APP_VERSION = _app_version()
APP_AUTHOR = "Schnuecks"
APP_NAME = "PlateShelf"
APP_REPO = "https://github.com/schnuecks/plateshelf"
APP_LICENSE = "AGPL-3.0"
# Labels are translated when displayed
ROLE_LABELS = {"admin": "Admin", "user": "Benutzer", "viewer": "Nur lesen"}
STATUSES = {"": "Ohne Status", "geplant": "Geplant", "gedruckt": "Gedruckt", "fehlgeschlagen": "Fehlgeschlagen"}


PUBLIC_PREFIXES = ("/static/",)
PUBLIC_PATHS = {"/login", "/login/oidc", "/login/oidc/callback", "/login/passkey/options", "/login/passkey",
                "/setup", "/healthz", "/appearance"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
NOBODY = {"id": None, "name": "", "role": "admin", "session_id": None}  # with AUTH=off everyone may do everything
_UNSET = object()


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


# Events in the log ("Einstellungen → Protokoll"); failures are highlighted
EVENT_LABELS = {
    "login": "Angemeldet",
    "login_failed": "Anmeldung fehlgeschlagen",
    "sso_linked": "Konto mit Anmeldedienst verbunden",
    "locked": "Gesperrt nach Fehlversuchen",
    "logout": "Abgemeldet",
    "setup": "Admin-Konto eingerichtet",
    "setup_failed": "Falscher Einrichtungscode",
    "password_changed": "Eigenes Passwort geändert",
    "password_failed": "Falsches bisheriges Passwort",
    "password_reset": "Passwort durch Admin gesetzt",
    "sessions_ended": "Andere Geräte abgemeldet",
    "user_created": "Benutzer angelegt",
    "user_deleted": "Benutzer gelöscht",
    "role_changed": "Rolle geändert",
    "token_created": "API-Token angelegt",
    "token_revoked": "API-Token widerrufen",
    "passkey_added": "Passkey hinzugefügt",
    "passkey_removed": "Passkey entfernt",
    "backup_restored": "Sicherung zurückgespielt",
}
EVENT_WARN = {"login_failed", "locked", "setup_failed", "password_failed"}


def audit(request: Request, kind: str, user_name: str = "", detail: str = "") -> None:
    """Write an event to the log, with the address and device of the request."""
    if auth.enabled():
        auth.log_event(kind, user_name, request.client.host if request.client else "",
                       request.headers.get("user-agent", ""), detail)


def current_user(request: Request) -> dict | None:
    """Signed-in user (session cookie or Basic Auth), determined once per request."""
    user = getattr(request.state, "user", _UNSET)
    if user is _UNSET:
        if not auth.enabled():
            user = NOBODY
        else:
            user = (auth.session_user(request.cookies.get(auth.COOKIE))
                    or auth.basic_auth_user(request.headers.get("authorization"),
                                            request.client.host if request.client else ""))
        request.state.user = user
    return user


def signed_in(request: Request) -> bool:
    return current_user(request) is not None


def can_edit(request: Request) -> bool:
    user = current_user(request)
    return bool(user) and user["role"] in ("admin", "user")


def is_admin(request: Request) -> bool:
    user = current_user(request)
    return bool(user) and user["role"] == "admin"


def allowed(role: str, method: str, path: str) -> bool:
    """Admins may do everything, users everything except the settings, "Nur lesen" only view.

    With "Nur lesen", logging out, language and theme as well as the user's own account stay allowed.
    """
    if role == "admin":
        return True
    if path == "/settings" or path.startswith("/settings/"):
        return False
    if role == "user":
        return True
    if method in SAFE_METHODS:
        return path != "/upload" and not path.startswith("/print/")
    return path in ("/logout", "/appearance") or path == "/account" or path.startswith("/account/")


def device_label(agent: str | None) -> str:
    """Label like "Firefox auf Windows" from the User-Agent header, for the device list."""
    agent = agent or ""
    browsers = (("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"), ("Chrome/", "Chrome"),
                ("Safari/", "Safari"), ("curl/", "curl"), ("python", "Python"))
    systems = (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"),
               ("Mac OS X", "macOS"), ("Linux", "Linux"))
    browser = next((name for key, name in browsers if key in agent), "")
    system = next((name for key, name in systems if key in agent), "")
    if browser and system:
        return _("{browser} auf {system}", browser=browser, system=system)
    return browser or system or _("Unbekanntes Gerät")


def _local_target(target: str) -> str:
    """Only paths of this site as the target after redirects, no foreign addresses."""
    if not target or "\\" in target or any(ord(c) < 32 or ord(c) == 127 for c in target):
        return "/"
    clean = target.replace("\\", "")
    parsed = urlparse(clean)
    if not parsed.netloc and not parsed.scheme and clean.startswith("/") and not clean.startswith("//"):
        return clean
    return "/"


def current_theme(request: Request) -> str:
    theme = request.cookies.get("design")
    return theme if theme in i18n.THEMES else i18n.default_theme()


templates = Jinja2Templates(directory=BASE / "templates")


# --- Formatting (language-dependent, see i18n) -----------------------------

def fmt_duration(sec) -> str:
    if not sec:
        return "–"
    sec = int(sec)
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return _("{d} d {h} h", d=d, h=h)
    if h:
        return f"{h} h {m:02d} min"
    return f"{max(m, 1)} min"


def strand(filaments: list[dict]) -> str:
    """CSS gradient with hard edges: filament colors proportional to weight."""
    total = sum(max(f.get("used_g") or 0, 0) for f in filaments)
    if not filaments:
        return "var(--line)"
    if total <= 0:
        total = len(filaments)
        filaments = [{**f, "used_g": 1} for f in filaments]
    stops, pos = [], 0.0
    for f in filaments:
        share = (f.get("used_g") or 0) / total * 100
        stops.append(f"{f['color']} {pos:.2f}% {pos + share:.2f}%")
        pos += share
    return f"linear-gradient(90deg, {', '.join(stops)})"


DARK_PRINT = 0.06  # relative luminance below which a print hardly shows on the dark build plate


def _luminance(color: str) -> float | None:
    c = (color or "").lstrip("#")[:6]
    if len(c) != 6:
        return None
    try:
        rgb = [int(c[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    except ValueError:
        return None
    lin = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def dark_print(filaments: list[dict]) -> bool:
    """The main filament (most weight) is so dark that the print vanishes on the dark plate:
    its preview then gets a light background (class bed-dark-print)."""
    main = max(filaments or [], key=lambda f: f.get("used_g") or 0, default=None)
    lum = _luminance(main.get("color", "")) if main else None
    return lum is not None and lum < DARK_PRINT


def fmt_size(n) -> str:
    if not n:
        return "0 MB"
    return fmt_num(n / 1024 / 1024, 1, "MB") if n >= 100 * 1024 else fmt_num(n / 1024, 0, "KB")


def fmt_datetime(ts) -> str:
    return f"{fmt_date(ts)} {time.strftime('%H:%M', time.localtime(ts))}" if ts else "–"


JOB_STATUSES = {"running": "Läuft", "completed": "Fertig", "cancelled": "Abgebrochen", "failed": "Fehlgeschlagen"}
templates.env.globals["JOB_STATUSES"] = JOB_STATUSES
templates.env.filters.update(duration=fmt_duration, num=fmt_num, money=fmt_money, date=fmt_date, strand=strand,
                             datetime=fmt_datetime,
                             printer_date=fmt_printer_date,
                             size=fmt_size)
templates.env.filters["dark_print"] = dark_print
templates.env.globals["STATUSES"] = STATUSES
templates.env.globals.update(_=_, ngettext=ngettext, lang=i18n.current, theme=current_theme,
                             LANGUAGES=i18n.LANGUAGES)

# Texts the JavaScript needs
JS_TEXTS = [
    "{pct} % übertragen", "Wird eingelesen …", "Übertragung fehlgeschlagen. Bitte erneut versuchen.",
    "G-Code wird aufbereitet: {pct} %", "Druckbahnen werden geladen", "Darstellung wird abgestimmt",
    "Die Vorschau konnte nicht erstellt werden: {error}", "Vorschau nicht verfügbar", "Aufbereitung fehlgeschlagen",
    "Abspielen", "Anhalten", "{printer}: {pct} %, Schicht {n} von {total}", "{printer}: Druck wird vorbereitet",
    "{printer}: Druck beendet", "Geometrie wird aufgebaut: {pct} %", "Vollbild", "Vollbild beenden", "Platte {n}", "Geschwindigkeit", "Volumenstrom", "Lüfter", "Düsentemperatur", "{n} von {total} ({mm} mm)", "Werkzeug {n}",
    "Außenwand", "Innenwand", "Überhangwand", "Infill", "Massives Infill", "Oberfläche", "Unterseite", "Brücke",
    "Lückenfüllung", "Schwebende Hülle", "Stützen", "Stützen-Kontakt", "Stützen-Übergang", "Reinigungsturm",
    "Brim", "Skirt", "Glätten", "Sonstiges", "{n} Drucke · nächster {pct} %",
]


def js_texts() -> dict[str, str]:
    return {t: _(t) for t in JS_TEXTS}


templates.env.globals["js_texts"] = js_texts
templates.env.globals.update(APP_NAME=APP_NAME, APP_VERSION=APP_VERSION, APP_AUTHOR=APP_AUTHOR, APP_REPO=APP_REPO,
                             APP_LICENSE=APP_LICENSE)


def month_label(month: dict, with_year: bool = False, january_year: bool = True) -> str:
    """Short month (or day) name for charts, with the year in January (or always, if requested)."""
    name = i18n.MONTHS[i18n.current()][month["month"] - 1]
    short = name if len(name) <= 4 else name[:3]
    if "day" in month:
        if with_year:
            return f"{month['day']}. {short} {month['year']}" if i18n.current() == "de" else f"{month['day']} {short} {month['year']}"
        return f"{month['day']}. {short}" if i18n.current() == "de" else f"{month['day']} {short}"
    if with_year:
        return f"{name} {month['year']}"
    return f"{short} {month['year']}" if january_year and month["month"] == 1 else short


templates.env.filters["month_label"] = month_label


SHORT_NAME = 40  # characters for the name in the short form


def live_name(job: dict) -> str:
    return job.get("project_name") or (job.get("remote_name") or "").rsplit("/", 1)[-1]


def live_text(job: dict, short: bool = False) -> str:
    """Text like "P2S: Benchy · 45 % · noch 32 min" for a running print. The short form "P2S: Benchy · 32 min"
    omits the progress (the dashboard shows it as a bar) and truncates long names."""
    name = live_name(job)
    if short and len(name) > SHORT_NAME:
        name = name[:SHORT_NAME - 1].rstrip() + "…"
    parts = [_("{printer}: {name}", printer=job["printer_name"], name=name) if name else job["printer_name"]]
    if job.get("progress") is not None and not short:
        parts.append(f"{fmt_num(job['progress'], 0)} %")
    if job.get("remaining_s"):
        time_left = fmt_duration(job["remaining_s"])
        parts.append(time_left if short else _("noch {time}", time=time_left))
    return " · ".join(parts)


def live_prints() -> list[dict]:
    """Running prints for the title bar and /api/printing: text, link target and individual values."""
    return [{"text": live_text(j), "short": live_text(j, short=True),
             "url": f"/p/{j['project_id']}#history" if j.get("project_id") else "/history",
             "progress": j.get("progress"), "printer": j["printer_name"], "name": live_name(j) or None,
             "project": j.get("project_id"), "job": j["id"],
             "remaining_min": round(j["remaining_s"] / 60) if j.get("remaining_s") else None,
             "remaining": fmt_duration(j["remaining_s"]) if j.get("remaining_s") else ""}
            for j in print_history.printing_now()]


templates.env.globals["live_prints"] = live_prints
templates.env.globals["live_view_on"] = print_history.live_view_enabled


def _asset_version() -> str:
    """Checksum over CSS/JS: changes with every update so that browsers reload."""
    import hashlib
    h = hashlib.sha1()
    for name in ("style.css", "app.js", "viewer.js", "timelapse.js", "geometry.js", "geometry-worker.js",
                 "styles/bonbon.css", "styles/werkbank.css", "styles/blaupause.css",
                 "styles/pinnwand.css"):
        path = BASE / "static" / name
        if path.exists():
            h.update(path.read_bytes())
    return h.hexdigest()[:10]


templates.env.globals["ASSET_V"] = _asset_version()
# Import map of the 3D preview: as fixed text so that the Content Security Policy allows it via hash
IMPORTMAP = ('{"imports": {"three": "/static/vendor/three.module.min.js", '
             f'"plateshelf/geometry": "/static/geometry.js?v={templates.env.globals["ASSET_V"]}"}}}}')
EARLY_SCRIPT = 'document.documentElement.classList.add("js")'
templates.env.globals.update(IMPORTMAP=IMPORTMAP, EARLY_SCRIPT=EARLY_SCRIPT)


THEME_LABELS = {"system": "Wie das System", "light": "Hell", "dark": "Dunkel"}
NEXT_THEME = {"system": "light", "light": "dark", "dark": "system"}
ONE_YEAR = 365 * 86400


def language_choice(request: Request) -> str:
    """Explicitly chosen language of this browser, empty = automatic."""
    lang = request.cookies.get("sprache")
    return lang if lang in i18n.LANGUAGES else ""


# Styles: every one except „Klassisch“ is an extra stylesheet in static/styles on top of style.css
STYLE_LABELS = {"klassisch": "Klassisch", "bonbon": "Bonbon", "werkbank": "Werkbank", "blaupause": "Blaupause",
                "pinnwand": "Pinnwand"}
# Browser bar colour (light, dark) = colour at the top of the page
STYLE_BARS = {"klassisch": ("#FFFFFF", "#1D2227"), "bonbon": ("#FFF3E6", "#160E2E"), "werkbank": ("#E9ECEE", "#4A5056"),
              "blaupause": ("#F1F3EE", "#0F3B7A"), "pinnwand": ("#6B4528", "#17191C")}


def default_style() -> str:
    """Style for all browsers without their own choice, set by the admin in the settings."""
    value = store.get_settings().get("stil")
    return value if value in i18n.STYLES else "klassisch"


def style_choice(request: Request) -> str:
    """Explicitly chosen style of this browser, empty = the default."""
    value = request.cookies.get("stil", "")
    return value if value in i18n.STYLES else ""


def current_style(request: Request) -> str:
    return style_choice(request) or default_style()


def current_url(request: Request) -> str:
    return request.url.path + (f"?{request.url.query}" if request.url.query else "")


templates.env.globals.update(auth_enabled=auth.enabled, history_enabled=print_history.enabled,
                             current_user=current_user, can_edit=can_edit, is_admin=is_admin,
                             device_label=device_label, ROLE_LABELS=ROLE_LABELS, EVENT_LABELS=EVENT_LABELS,
                             EVENT_WARN=EVENT_WARN)
def oidc_offered(request: Request) -> bool:
    return oidc.available(request.url.hostname)


templates.env.globals.update(password_login=auth.password_login, passkey_login=passkeys.any_registered)
templates.env.globals.update(oidc_offered=oidc_offered, oidc_name=oidc.provider_name,
                             oidc_admin_group=oidc.admin_group_set)
templates.env.globals.update(language_choice=language_choice, current_url=current_url, THEME_LABELS=THEME_LABELS,
                             NEXT_THEME=NEXT_THEME, current_style=current_style, style_choice=style_choice,
                             default_style=default_style, STYLE_LABELS=STYLE_LABELS, STYLE_BARS=STYLE_BARS)


def _deleted_entry(request: Request) -> dict | None:
    """Entry for the "… in den Papierkorb verschoben" message with an undo button."""
    raw = request.query_params.get("deleted", "")
    if not raw.isdigit():
        return None
    with store.connect() as con:
        row = con.execute("SELECT id, kind, label FROM trash WHERE id = ?", (int(raw),)).fetchone()
    return dict(row) if row else None


templates.env.globals["deleted_entry"] = _deleted_entry


def fmt_ago(ts) -> str:
    if not ts:
        return _("noch nie")
    mins = int((time.time() - ts) // 60)
    if mins < 1:
        return _("gerade eben")
    if mins < 60:
        return _("vor {n} min", n=mins)
    return _("vor {n} h", n=mins // 60)


templates.env.filters["ago"] = fmt_ago
