import json
import re

import pytest
from fastapi.testclient import TestClient

from app import i18n


@pytest.fixture
def client(lib, monkeypatch):
    from app import main
    monkeypatch.setenv("SCAN_INTERVAL", "3600")
    with TestClient(main.app) as c:
        yield c


@pytest.fixture
def lang():
    """Set the language for formatting tests and switch back to German afterwards."""
    yield i18n.set_language
    i18n.set_language("de")
    i18n.set_currency("€")


def test_every_text_is_translated():
    from i18n_extract import check
    for code, report in check().items():
        assert report["missing"] == [], f"{code}: fehlende Übersetzungen"
        assert report["unused"] == [], f"{code}: überzählige Einträge"


def test_placeholders_match():
    fields = re.compile(r"\{(\w+)\}")
    for code in i18n.LANGUAGES:
        if code == i18n.FALLBACK:
            continue
        for msg, text in i18n.catalog(code).items():
            assert sorted(fields.findall(msg)) == sorted(fields.findall(text)), f"{code}: {msg!r} -> {text!r}"


def test_pick_language(monkeypatch):
    monkeypatch.delenv("DEFAULT_LANGUAGE", raising=False)
    assert i18n.pick_language(None, "fr-CH,fr;q=0.9,en;q=0.8") == "fr"
    assert i18n.pick_language(None, "pt-BR,en;q=0.5") == "en"
    assert i18n.pick_language(None, "ja") == "en"  # not supported: English
    assert i18n.pick_language(None, None) == "en"
    assert i18n.pick_language("it", "fr") == "it"  # cookie takes precedence
    monkeypatch.setenv("DEFAULT_LANGUAGE", "nl")
    assert i18n.pick_language(None, "fr") == "nl"  # default beats browser language
    assert i18n.pick_language("es", "fr") == "es"


def test_formats_per_language(lang):
    lang("en")
    assert i18n.fmt_num(1234.5, 1) == "1,234.5"
    assert i18n.fmt_money(2.3) == "€ 2.30"
    assert i18n.fmt_printer_date("Aug 22 07:06") == "August 22 07:06"
    lang("fr")
    assert i18n.fmt_num(1234.5, 1) == "1 234,5"
    assert i18n.fmt_printer_date("Nov 29 2025") == "29 novembre 2025"
    lang("es")
    assert i18n.fmt_printer_date("Aug 22 07:06") == "22 de agosto 07:06"
    assert i18n.gettext("Platte {n}", n=2) == "Placa 2"
    assert i18n.ngettext("{n} Datei", "{n} Dateien", 1) == "1 archivo"
    lang("de")
    assert i18n.fmt_money(2.3) == "2,30 €"
    assert i18n.fmt_money(0.001) == "< 0,01 €"


def test_money_uses_configured_currency(lang):
    lang("en")
    i18n.set_currency("A$")
    assert i18n.fmt_money(2.3) == "A$ 2.30"
    assert i18n.fmt_money(0.001) == "< A$ 0.01"
    lang("de")
    assert i18n.fmt_money(2.3) == "2,30 A$"
    assert i18n.fmt_money(2.3, symbol="CHF") == "2,30 CHF"
    assert i18n.fmt_money(None) == "–"
    i18n.set_currency("")
    assert i18n.fmt_money(2.3) == "2,30 €"


def test_currency_detection_helpers():
    assert i18n.currency_for_timezone("Europe/Berlin") == "€"
    assert i18n.currency_for_timezone(":Europe/Zurich") == "CHF"
    assert i18n.currency_for_timezone("Australia/Sydney") == "A$"
    assert i18n.currency_for_timezone("America/New_York") == "$"
    assert i18n.currency_for_timezone("America/Indiana/Indianapolis") == "$"
    assert i18n.currency_for_timezone("America/Toronto") == "CA$"
    assert i18n.currency_for_timezone("Europe/London") == "£"
    assert i18n.currency_for_timezone("Asia/Tokyo") == "¥"
    for unknown in (None, "", "UTC", "Etc/UTC", "GMT", "Mars/Olympus"):
        assert i18n.currency_for_timezone(unknown) is None

    assert i18n.currency_for_accept_language("en-AU,en;q=0.9") == "A$"
    assert i18n.currency_for_accept_language("de-CH,de;q=0.9,en-US;q=0.8") == "CHF"
    assert i18n.currency_for_accept_language("en;q=0.9,en-GB;q=0.8") == "£"
    assert i18n.currency_for_accept_language("en-US;q=0.5,de-DE;q=0.9") == "€"
    assert i18n.currency_for_accept_language("zh-Hans-CN,zh;q=0.9") == "¥"
    assert i18n.currency_for_accept_language("en-US;q=0,en-GB;q=0.5") == "£"
    for no_region in (None, "", "en,de;q=0.8", "es-419,es;q=0.9", "xx-ZZ"):
        assert i18n.currency_for_accept_language(no_region) is None


def test_user_error_translates_fields(lang):
    err = i18n.UserError("{label}: {field} fehlt", label="P1S", field="Zugangscode")
    assert str(err) == "P1S: Zugangscode fehlt"
    lang("en")
    assert err.translated() == "P1S: Access code is missing"


def test_language_and_theme_in_pages(client, monkeypatch):
    monkeypatch.delenv("DEFAULT_LANGUAGE", raising=False)
    monkeypatch.delenv("DEFAULT_THEME", raising=False)
    page = client.get("/", headers={"Accept-Language": "en-US,en;q=0.9"}).text
    assert '<html lang="en">' in page and "Settings" in page and "Upload" in page
    assert "data-theme" not in page  # system is the default
    assert 'name="design" value="light"' in page  # clicking the icon switches to light

    # Language from the title bar menu: only the language changes, back to the page
    # Only back to a page of this site: "/\evil.example" would become "//evil.example" in the browser
    for bad in ("//evil.example", r"/\evil.example", "https://evil.example"):
        r = client.post("/appearance", data={"sprache": "it", "next": bad}, follow_redirects=False)
        assert r.headers["location"] == "/", bad
    r = client.post("/appearance", data={"sprache": "it", "next": "/trash"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/trash"
    assert "sprache=it" in r.headers["set-cookie"] and "design=" not in r.headers["set-cookie"]
    assert "httponly" in r.headers["set-cookie"].lower()   # no script needs to read it
    r = client.post("/appearance", data={"design": "dark", "next": "/settings"}, follow_redirects=False)
    assert "design=dark" in r.headers["set-cookie"] and "sprache" not in r.headers["set-cookie"]
    assert "httponly" in r.headers["set-cookie"].lower()
    client.cookies.set("sprache", "it")
    client.cookies.set("design", "dark")
    page = client.get("/settings").text
    assert '<html lang="it" data-theme="dark">' in page and "Impostazioni" in page
    assert 'name="design" value="system"' in page  # after dark comes system again
    assert 'value="it" lang="it" role="menuitemradio" aria-checked="true"' in page
    texts = json.loads(re.search(r'<script id="i18n" type="application/json">(.*?)</script>', page).group(1))
    assert texts["Außenwand"] == "Parete esterna"

    # Automatic: cookie is removed, then the browser language applies again
    r = client.post("/appearance", data={"sprache": "auto"}, follow_redirects=False)
    assert 'sprache=""' in r.headers["set-cookie"] or "sprache=;" in r.headers["set-cookie"]
    # Only paths of this site as target, no foreign addresses
    for bad in ("https://example.com/", "//example.com/"):
        r = client.post("/appearance", data={"design": "light", "next": bad}, follow_redirects=False)
        assert r.headers["location"] == "/"
    client.cookies.clear()
    monkeypatch.setenv("DEFAULT_THEME", "light")
    assert '<html lang="en" data-theme="light">' in client.get("/").text  # without default: English



def test_style_default_and_own_choice(client):
    """Style: the admin sets the default in the settings, every browser can pick its own."""
    page = client.get("/").text
    assert "data-style" not in page and "/static/styles/" not in page  # classic: only style.css
    assert 'name="stil" value="auto" role="menuitemradio" aria-checked="true"' in page
    r = client.post("/settings/style", data={"stil": "blaupause"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings?style=1#style"
    page = client.get("/").text
    assert 'data-style="blaupause"' in page and "/static/styles/blaupause.css" in page
    assert client.post("/settings/style", data={"stil": "../style"}, follow_redirects=False).status_code == 303
    assert 'data-style="blaupause"' in client.get("/").text  # unknown values are ignored

    r = client.post("/appearance", data={"stil": "pinnwand", "next": "/history"}, follow_redirects=False)
    assert r.headers["location"] == "/history" and "stil=pinnwand" in r.headers["set-cookie"]
    assert "httponly" in r.headers["set-cookie"].lower()
    client.cookies.clear()
    client.cookies.set("stil", "pinnwand")
    page = client.get("/").text
    assert 'data-style="pinnwand"' in page and 'content="#6B4528"' in page  # browser bar in the frame colour
    assert 'name="stil" value="pinnwand" role="menuitemradio" aria-checked="true"' in page
    client.cookies.clear()
    client.cookies.set("stil", "klassisch")
    assert "data-style" not in client.get("/").text  # own choice beats the default
    r = client.post("/appearance", data={"stil": "auto"}, follow_redirects=False)
    assert 'stil=""' in r.headers["set-cookie"] or "stil=;" in r.headers["set-cookie"]
    client.cookies.clear()
    client.cookies.set("stil", "gibtsnicht")
    assert 'data-style="blaupause"' in client.get("/").text

def test_printer_errors_are_translated(client, monkeypatch):
    from app import printer_import as pi
    monkeypatch.setattr(pi, "sync_all", lambda: None)
    client.cookies.set("sprache", "fr")
    r = client.post("/settings/printers", data={
        "db_id": [""], "name": ["Neu"], "ip": ["192.0.2.31"], "serial": ["S2"], "code": [""]})
    assert r.status_code == 400 and "Neu : Code d’accès manquant" in r.text


def test_preview_status_translates_errors(client, lib, sample, monkeypatch):
    """Regression: the preview API overwrote the translation function _ with a variable."""
    from app import gcode_preview, store
    sample(lib / "Teil.gcode.3mf", [{"idx": 1, "sec": 60, "layers": 2, "fil": [(1, "#FF0000FF", 1.0)]}])
    store.scan(wait=True)
    with store.connect() as con:
        fid = con.execute("SELECT id FROM files").fetchone()[0]
    monkeypatch.setattr(gcode_preview, "status",
                        lambda *a, **k: {"state": "error", "progress": 0, "error": "Keine Druckbahnen im G-Code gefunden"})
    client.cookies.set("sprache", "en")
    r = client.get(f"/api/preview/{fid}/1")
    assert r.status_code == 200 and r.json()["error"] == "No toolpaths found in the G-code"
