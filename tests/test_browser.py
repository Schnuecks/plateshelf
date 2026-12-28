"""Browser test: pages and 3D preview in real Chromium, without JavaScript errors.

Runs as a separate job in CI. Locally only if Playwright is installed:
    pip install playwright && python -m playwright install chromium
"""
import math
import socket
import threading
import time
import zipfile
from pathlib import Path

import pytest

playwright_api = pytest.importorskip("playwright.sync_api")


def _gcode(layers: int = 12) -> str:
    """Small cylinder with real toolpaths, speeds, fan, retractions and seam."""
    epm = 0.0349
    out = ["; HEADER_BLOCK_START", f"; total layer number: {layers}", "; HEADER_BLOCK_END",
           "M83", "M104 S220", "M106 P1 S0"]
    cx = cy = 128.0
    for k in range(layers):
        z = round(0.2 * (k + 1), 2)
        out += ["; CHANGE_LAYER", f"; Z_HEIGHT: {z}", f"G1 Z{z}"]
        if k == 1:
            out += ["M104 S210", "M106 P1 S255"]
        for r, feat, f in ((10.0, "Outer wall", 3000), (9.58, "Inner wall", 6000)):
            out += [f"; FEATURE: {feat}", "G1 E-0.8 F2400", f"G0 X{cx + r:.3f} Y{cy:.3f}", "G1 E0.8 F2400"]
            last = (cx + r, cy)
            for i in range(1, 61):
                a = 2 * math.pi * i / 60
                x, y = cx + r * math.cos(a), cy + r * math.sin(a)
                out.append(f"G1 X{x:.3f} Y{y:.3f} E{math.dist(last, (x, y)) * epm:.5f} F{f}")
                last = (x, y)
        out.append("; FEATURE: Sparse infill")
        for d in range(-8, 9, 4):
            out += [f"G0 X{cx - 8:.3f} Y{cy + d:.3f}", f"G1 X{cx + 8:.3f} Y{cy + d:.3f} E{16 * epm:.5f} F12000"]
    return "\n".join(out) + "\n"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """PlateShelf with a sample library in its own thread."""
    import uvicorn
    from make_sample import make

    from app import store

    root = tmp_path_factory.mktemp("browser")
    library, data = root / "library", root / "data"
    library.mkdir()
    saved = {k: getattr(store, k) for k in ("LIBRARY_DIR", "DATA_DIR", "DB_PATH", "THUMB_DIR", "PREBUILD")}
    store.LIBRARY_DIR, store.DATA_DIR = library, data
    store.DB_PATH, store.THUMB_DIR, store.PREBUILD = data / "plateshelf.sqlite", data / "thumbs", False

    # File with real toolpaths for the 3D preview
    model = library / "Zylinder.gcode.3mf"
    make(model, [{"idx": 1, "sec": 900, "layers": 12, "fil": [(1, "#E0404AFF", 5.0)]}], colours=("#E0404AFF",))
    with zipfile.ZipFile(model) as z:
        items = {n: z.read(n) for n in z.namelist()}
    items["Metadata/plate_1.gcode"] = _gcode().encode()
    with zipfile.ZipFile(model, "w") as z:
        for n, d in items.items():
            z.writestr(n, d)
    make(library / "Clips.gcode.3mf", [{"idx": 1, "sec": 600, "layers": 5, "fil": [(1, "#F2C94CFF", 3.0)]}])
    from test_gcode_file import prusa_gcode
    (library / "Benchy_MK4S.gcode").write_text(prusa_gcode())  # plain G-code from PrusaSlicer

    from app import main
    store.init_db()
    store.scan(wait=True)
    with store.connect() as con:  # a print with a note, so history and project page show their forms
        con.execute("INSERT INTO print_jobs (printer, printer_name, job_key, local_path, status, started, ended, note, "
                    "rating) VALUES ('S', 'P1S', 'b1', 'Zylinder.gcode.3mf', 'completed', ?, ?, 'Sauber gedruckt', 1)",
                    (time.time() - 3600, time.time()))
        # … and the states that stand out: failed, cancelled and without a file
        for key, path, status in (("b2", "Zylinder.gcode.3mf", "failed"), ("b3", "Zylinder.gcode.3mf", "cancelled"),
                                  ("b4", None, "completed")):
            con.execute("INSERT INTO print_jobs (printer, printer_name, job_key, local_path, remote_name, status, "
                        "started, ended) VALUES ('S2', 'X1C', ?, ?, 'plate_1.gcode', ?, ?, ?)",
                        (key, path, status, time.time() - 90000, time.time() - 88000))
        con.execute("UPDATE projects SET status = 'gedruckt' WHERE name = 'Zylinder'")
        con.execute("UPDATE projects SET status = 'fehlgeschlagen' WHERE name = 'Clips'")
        jid = con.execute("SELECT id FROM print_jobs WHERE job_key = 'b4'").fetchone()[0]
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while not srv.started:
        if time.time() > deadline:
            raise RuntimeError("Server startet nicht")
        time.sleep(0.05)
    with store.connect() as con:
        fid = con.execute("SELECT id FROM files WHERE path = 'Zylinder.gcode.3mf'").fetchone()[0]
        pid = con.execute("SELECT project_id FROM files WHERE id = ?", (fid,)).fetchone()[0]
        gcode_fid = con.execute("SELECT id FROM files WHERE path = 'Benchy_MK4S.gcode'").fetchone()[0]
    yield {"url": f"http://127.0.0.1:{port}", "fid": fid, "pid": pid, "gcode_fid": gcode_fid, "jid": jid}
    srv.should_exit = True
    thread.join(timeout=10)
    for k, v in saved.items():
        setattr(store, k, v)


@pytest.fixture(scope="module")
def browser():
    with playwright_api.sync_playwright() as p:
        # Software WebGL, so the 3D preview also runs without a GPU (CI)
        b = p.chromium.launch(args=["--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"])
        yield b
        b.close()


@pytest.fixture
def page(browser):
    """New page; collects JavaScript errors and console error messages."""
    # The tests inject scripts themselves (axe-core, waiting via function); the app's strict
    # Content-Security-Policy would block that. test_pages_run_under_csp checks it.
    context = browser.new_context(viewport={"width": 1280, "height": 800}, locale="de-DE", bypass_csp=True)
    pg = context.new_page()
    pg.errors = []
    pg.on("pageerror", lambda exc: pg.errors.append(f"Fehler: {exc}"))
    pg.on("console", lambda msg: pg.errors.append(f"Konsole: {msg.text}") if msg.type == "error" else None)
    yield pg
    context.close()


@pytest.mark.parametrize("path", ["/", "/p/{pid}", "/settings", "/history", "/trash", "/upload", "/about"])
def test_pages_without_errors(server, page, path):
    foreign = []
    page.on("request", lambda req: foreign.append(req.url) if not req.url.startswith((server["url"], "data:")) else None)
    response = page.goto(server["url"] + path.format(**server))
    assert response.status == 200
    page.wait_for_load_state("networkidle")
    assert page.locator("footer.site-footer").is_visible()
    assert page.errors == []
    assert foreign == []  # nothing from foreign servers (fonts, scripts …), also works without internet


AXE = Path(__file__).parent / "vendor" / "axe.min.js"  # axe-core 4.13 (MPL-2.0), tests only


@pytest.mark.parametrize("path", ["/", "/p/{pid}", "/settings", "/history", "/statistics", "/trash", "/upload",
                                  "/about", "/view/{fid}/1", "/history/{jid}/assign"])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_accessibility(server, page, path, theme):
    """Accessibility per WCAG 2 A/AA with axe-core: no serious or critical violations."""
    page.context.add_cookies([{"name": "design", "value": theme, "url": server["url"]}])
    _check_accessibility(page, server["url"] + path.format(**server))


@pytest.mark.parametrize("path", ["/", "/p/{pid}", "/settings", "/history", "/statistics", "/upload", "/view/{fid}/1"])
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("style", ["bonbon", "werkbank", "blaupause", "pinnwand"])
def test_accessibility_of_styles(server, page, path, theme, style):
    """Every style in light and dark: contrast and the rest of WCAG 2 A/AA as for the classic one."""
    page.context.add_cookies([{"name": "design", "value": theme, "url": server["url"]},
                              {"name": "stil", "value": style, "url": server["url"]}])
    _check_accessibility(page, server["url"] + path.format(**server))
    assert page.locator("html").get_attribute("data-style") == style
    assert page.errors == []


# Text whose nearest background is the page itself, with its contrast against the page color. axe-core skips
# it in styles with a patterned page, because it cannot measure the contrast against an image.
ON_THE_PAGE = r"""() => {
    const rgba = (color) => {
        const c = document.createElement('canvas').getContext('2d');
        c.fillStyle = color; c.fillRect(0, 0, 1, 1);
        return [...c.getImageData(0, 0, 1, 1).data];
    };
    const luminance = (c) => {
        const [r, g, b] = c.slice(0, 3).map(v => v / 255).map(v => v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4);
        return .2126 * r + .7152 * g + .0722 * b;
    };
    const page = luminance(rgba(getComputedStyle(document.documentElement).getPropertyValue('--bg').trim()));
    const poor = {};
    const texts = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    while (texts.nextNode()) {
        const el = texts.currentNode.parentElement;
        if (!texts.currentNode.data.trim() || el.closest('script, style, noscript, option, svg')) continue;
        if (!el.checkVisibility({visibilityProperty: true, opacityProperty: true}) || el.offsetWidth < 2) continue;
        let box = el;
        while (box !== document.body) {
            const s = getComputedStyle(box);
            if (s.backgroundImage !== 'none' || rgba(s.backgroundColor)[3] > 140) break;
            box = box.parentElement;
        }
        if (box !== document.body) continue;
        const text = luminance(rgba(getComputedStyle(el).color));
        const contrast = (Math.max(text, page) + .05) / (Math.min(text, page) + .05);
        if (contrast < 4.5) poor[`${el.tagName}.${el.className} ${contrast.toFixed(1)}`] = texts.currentNode.data.trim().slice(0, 40);
    }
    return poor;
}"""


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("style", ["klassisch", "bonbon", "werkbank", "blaupause", "pinnwand"])
def test_text_and_status_colors_of_styles(server, page, monkeypatch, theme, style):
    """Text straight on the page is readable everywhere, "finished" and "failed" have clearly different colors."""
    monkeypatch.setenv("PRINT_SEND", "true")
    page.context.add_cookies([{"name": "design", "value": theme, "url": server["url"]},
                              {"name": "stil", "value": style, "url": server["url"]}])
    for path in ("/", "/?q=zzz", "/p/{pid}", "/settings", "/statistics", "/upload", "/about", "/trash",
                 "/print/{fid}/1", "/history/{jid}/assign", "/history"):
        assert page.goto(server["url"] + path.format(**server)).status == 200, path
        assert page.evaluate(ON_THE_PAGE) == {}, path
    done, failed = (page.locator(f".{name}").first.evaluate("e => getComputedStyle(e).color.match(/[\\d.]+/g).map(Number)")
                    for name in ("job-completed", "job-failed"))
    assert math.dist(done[:3], failed[:3]) > 100, (done, failed)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_form_fields_match_light_paper(server, page, theme):
    """Style "Pinnwand": the paper stays light in the dark, so its form fields must not be drawn dark."""
    page.context.add_cookies([{"name": "design", "value": theme, "url": server["url"]},
                              {"name": "stil", "value": "pinnwand", "url": server["url"]}])
    page.goto(server["url"] + "/history")
    assert page.locator("[data-bulk-item]").first.evaluate("e => getComputedStyle(e).colorScheme") == "light"


def test_accessibility_sign_in_pages(server, page, monkeypatch):
    """Setup and login are the first things new users see."""
    from app import auth, store
    monkeypatch.setenv("AUTH", "on")
    _check_accessibility(page, server["url"] + "/setup")
    user_id = auth.create_user("tester", "geheim-123", "admin")
    try:
        _check_accessibility(page, server["url"] + "/login")
    finally:
        with store.connect() as con:
            con.execute("DELETE FROM users WHERE id = ?", (user_id,))


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_browser_bar_matches_top_bar(server, page, theme):
    """Phone: browser/status bar in the header color, even when the theme is set explicitly."""
    page.context.add_cookies([{"name": "design", "value": theme, "url": server["url"]}])
    page.goto(server["url"] + "/")
    colors = page.evaluate("""() => ({
        meta: [...document.querySelectorAll('meta[name=theme-color]')].map(m => m.content),
        bar: getComputedStyle(document.querySelector('.topbar')).backgroundColor })""")
    expected = {"light": ("#FFFFFF", "rgb(255, 255, 255)"), "dark": ("#1D2227", "rgb(29, 34, 39)")}[theme]
    assert colors["meta"] == [expected[0]] and colors["bar"] == expected[1], colors
    assert "viewport-fit=cover" in page.get_attribute("meta[name=viewport]", "content")


def _check_accessibility(page, url):
    page.goto(url)
    page.wait_for_load_state("networkidle")
    page.add_script_tag(path=str(AXE))
    result = page.evaluate("""async () => {
        const r = await axe.run(document, {runOnly: {type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]}});
        return {passes: r.passes.length, violations: r.violations.filter(v => ["serious", "critical"].includes(v.impact))
            .map(v => `${v.id} (${v.impact}): ${v.help} -> ${v.nodes.slice(0, 3).map(n => n.target.join(" ")).join(" | ")}`)};
    }""")
    assert result["passes"] > 10  # axe really did check
    assert result["violations"] == [], "\n".join(result["violations"])


def test_fonts_are_served_locally(server, page):
    page.goto(server["url"] + "/")
    page.wait_for_load_state("networkidle")
    loaded = page.evaluate("""async () => {
        await document.fonts.ready;
        return [document.fonts.check('400 16px "Barlow"'), document.fonts.check('600 16px "Barlow Semi Condensed"'),
                [...document.fonts].filter(f => f.status === "loaded").map(f => f.family + " " + f.weight)];
    }""")
    assert loaded[0] and loaded[1], loaded
    assert any(name.startswith('"Barlow Semi Condensed"') or name.startswith("Barlow Semi Condensed") for name in loaded[2]), loaded


def test_viewer_loading_on_phone(server, browser):
    """Phone: loading indicator centered, 3D area spaced from the header and not wider than the screen."""
    context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True, locale="de-DE")
    pg = context.new_page()
    pg.route("**/api/preview/**", lambda route: None)  # never answer: the loading indicator stays
    pg.goto(f"{server['url']}/view/{server['fid']}/1", wait_until="domcontentloaded")
    pg.wait_for_selector("#viewer-loading-bar")
    m = pg.evaluate("""() => {
        const r = s => document.querySelector(s).getBoundingClientRect();
        const stage = r('.viewer-stage'), bar = r('#viewer-loading-bar'), top = r('.topbar');
        return {offset: (bar.left + bar.width / 2) - (stage.left + stage.width / 2), gap: stage.top - top.bottom,
                left: stage.left, right: innerWidth - stage.right, wide: document.documentElement.scrollWidth > innerWidth};
    }""")
    context.close()
    assert abs(m["offset"]) <= 1, m
    assert m["gap"] >= 8 and m["left"] >= 8 and m["right"] >= 8 and not m["wide"], m


def test_viewer_on_phone_keeps_layer_controls_in_view(server, browser):
    """Phone: the page does not scroll, layer and playback sliders are visible right away,
    the remaining settings open with „Optionen“."""
    context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True,
                                  locale="de-DE", bypass_csp=True)
    pg = context.new_page()
    pg.goto(f"{server['url']}/view/{server['fid']}/1")
    pg.wait_for_function("document.getElementById('viewer-loading').hidden", timeout=60_000)
    assert pg.evaluate("document.documentElement.scrollHeight - innerHeight") <= 1
    for sel in ("#layer-max", "#play", "#options-toggle"):
        assert pg.locator(sel).is_visible() and pg.locator(sel).bounding_box()["y"] < 844, sel
    assert not pg.locator("#legend").is_visible()
    pg.locator("#options-toggle").click()
    assert pg.locator("#legend").is_visible() and pg.locator("#options-toggle").inner_text() == "Fertig"
    pg.locator("#options-toggle").click()
    assert not pg.locator("#legend").is_visible()
    context.close()


def test_viewer_loads_and_all_controls_work(server, page):
    page.goto(f"{server['url']}/view/{server['fid']}/1")
    # Preview ready: loading notice gone, control panel present, layer display set.
    # On a JavaScript error, abort immediately and report it instead of waiting for the timeout.
    deadline = time.time() + 60
    while page.locator("#viewer-loading").is_visible():
        assert page.errors == [], page.errors
        assert time.time() < deadline, "Vorschau lädt nicht: " + page.locator("#viewer-loading-text").inner_text()
        page.wait_for_timeout(250)
    assert page.locator("#viewer-panel").is_visible()
    assert "12 von 12" in page.locator("#layer-label").inner_text()

    # All color modes that have data
    for mode in ("feature", "uni", "speed", "flow", "fan", "temp", "tool"):
        button = page.locator(f'[data-mode="{mode}"]')
        assert button.is_enabled(), mode
        button.click()
        assert button.get_attribute("aria-pressed") == "true", mode
    page.locator('[data-mode="speed"]').click()
    assert "mm/s" in page.locator(".metric-legend").inner_text()
    page.locator('[data-mode="tool"]').click()

    # Overlays with count
    for key in ("travel", "retract", "seam"):
        box = page.locator(f"#show-{key}")
        assert box.is_enabled(), key
        box.check()
    assert page.locator("#show-seam").locator("xpath=..").locator(".extra-count").inner_text() == "12"

    # Layer slider and „Nur diese Schicht“
    page.locator("#layer-max").fill("5")
    assert "6 von 12" in page.locator("#layer-label").inner_text()
    page.locator("#layer-single").check()
    page.locator("#layer-single").uncheck()

    # Playback: space starts, position advances, space stops
    page.locator("#viewer-canvas").click()
    page.keyboard.press("Space")
    page.wait_for_function("document.getElementById('play').getAttribute('aria-label') === 'Anhalten'")
    page.wait_for_function("Number(document.getElementById('layer-progress').value) < 1000", timeout=10_000)
    page.keyboard.press("Space")
    # Speed: up to 1000× for large prints; the whole print then plays through in seconds
    speed = page.locator("#play-speed")
    labels = []
    for _ in range(5):
        speed.click()
        labels.append(speed.inner_text())
    assert labels == ["50×", "200×", "1000×", "1×", "10×"], labels
    for _ in range(3):  # back to 1000×
        speed.click()
    page.locator("#layer-max").fill("0")
    page.locator("#play").click()
    page.wait_for_function("document.getElementById('play').getAttribute('aria-label') === 'Abspielen'", timeout=15_000)
    assert "12 von 12" in page.locator("#layer-label").inner_text()

    # View, depth shading, save image
    page.locator("#view-top").click()
    page.locator("#ao-toggle").uncheck()
    page.locator("#ao-toggle").check()
    page.locator("#view-reset").click()
    with page.expect_download() as download:
        page.locator("#view-png").click()
    assert download.value.suggested_filename.endswith(".png")

    page.wait_for_timeout(500)  # catch delayed errors (e.g. in the draw call)
    assert page.errors == []


def test_viewer_playback_draws_nothing_outside_the_print(server, page):
    """During playback the segment currently being printed ends at the nozzle: previously, at low
    progress, it stuck out past the path as a long line, even far beside the model."""
    import io

    from PIL import Image

    page.set_viewport_size({"width": 1000, "height": 800})
    page.goto(f"{server['url']}/view/{server['fid']}/1")
    page.wait_for_function("document.getElementById('viewer-loading').hidden", timeout=60_000)
    page.locator("#view-top").click()
    page.locator("#layer-single").check()
    page.locator("#layer-max").fill("5")
    page.locator("#layer-max").dispatch_event("input")
    canvas = page.locator("#viewer-canvas")

    def orange_columns(value):
        page.locator("#layer-progress").fill(str(value))
        page.locator("#layer-progress").dispatch_event("input")
        page.wait_for_timeout(60)
        img = Image.open(io.BytesIO(canvas.screenshot())).convert("RGB").resize((200, 160))
        px = img.load()
        return {x for x in range(200) for y in range(160) if px[x, y][0] > 170 and px[x, y][2] < 110}

    full = orange_columns(1000)
    lo, hi = min(full), max(full)
    for value in range(760, 1000, 6):  # infill paths at the end of the layer, shortly after they start
        cols = orange_columns(value)
        assert not cols or (min(cols) >= lo - 3 and max(cols) <= hi + 3), value


def test_viewer_for_plain_gcode(server, page):
    page.goto(f"{server['url']}/view/{server['gcode_fid']}/1")
    page.wait_for_function("document.getElementById('viewer-loading').hidden", timeout=60_000)
    assert "2 von 2" in page.locator("#layer-label").inner_text()
    assert page.locator("#viewer").get_attribute("data-bed") == "0.0,-4.0,250.0,210.0"  # MK4S bed
    page.locator('[data-mode="feature"]').click()
    assert "Außenwand" in page.locator("#viewer-panel").inner_text()
    assert page.errors == []


def test_settings_printer_dots_update_by_themselves(server, page):
    """The dot in front of the printer shows, without reloading, whether it is currently reachable."""
    import socket

    from app import printer_import as pi
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    pi.save_printers([{"db_id": None, "kind": "prusalink", "name": "MINI",
                       "ip": f"127.0.0.1:{listener.getsockname()[1]}", "code": "x"}])
    pi._probe_cache.update(at=0.0, result={})
    try:
        pi.state["printers"][pi.load_printers()[0]["id"]] = {"error": "x", "error_msg": "nicht erreichbar, ausgeschaltet oder im Standby? ({detail})",
                                                             "error_args": {"detail": "gaierror"}, "kind": "prusalink"}
        page.goto(server["url"] + "/settings#printers")
        assert "gaierror" in page.locator("[data-printer-status]").inner_text()
        page.wait_for_selector("[data-printer-dot].is-ok", timeout=10_000)
        assert "Wieder erreichbar" in page.locator("[data-printer-status]").inner_text()   # text follows the dot
        listener.close()                          # printer off
        pi._probe_cache.update(at=0.0)
        page.wait_for_selector("[data-printer-dot].is-error", timeout=15_000)
        assert "Nicht erreichbar" in page.locator("[data-printer-status]").inner_text()
    finally:
        pi.state["printers"].clear()
        listener.close()
        pi.save_printers([])


def test_printer_type_switches_fields(server, page):
    page.goto(server["url"] + "/settings")
    row = page.locator(".printer-new [data-printer]")
    page.locator(".printer-new").evaluate("d => { d.open = true; }")  # already open when there are no printers
    assert row.locator("[name=serial]").is_visible()
    row.locator("[name=kind]").select_option("moonraker")
    assert not row.locator("[name=serial]").is_visible()
    assert row.get_by_text("API-Schlüssel (optional)").is_visible()
    row.locator("[name=kind]").select_option("prusalink")
    assert not row.locator("[name=serial]").is_visible()
    assert row.get_by_text("Passwort", exact=True).is_visible()
    assert not row.get_by_text("API-Schlüssel (optional)").is_visible()
    row.locator("[name=kind]").select_option("octoprint")
    assert not row.locator("[name=serial]").is_visible()
    assert row.get_by_text("API-Schlüssel", exact=True).is_visible()
    assert not row.get_by_text("Passwort", exact=True).is_visible()
    row.locator("[name=kind]").select_option("bambu")
    assert row.locator("[name=serial]").is_visible()
    assert not row.get_by_text("Passwort", exact=True).is_visible()
    assert page.errors == []


def test_settings_sections(server, page, monkeypatch):
    """Settings: one section at a time, switching via the side navigation, a switch saves immediately."""
    monkeypatch.delenv("PRINT_HISTORY", raising=False)
    page.goto(server["url"] + "/settings")
    assert page.locator("#printers").is_visible() and not page.locator("#power").is_visible()
    page.locator('.settings-nav a[href="#power"]').click()
    assert page.locator("#power").is_visible() and not page.locator("#printers").is_visible()
    assert page.locator('.settings-nav a[href="#power"]').get_attribute("aria-current") == "page"
    page.locator('.settings-nav a[href="#history"]').click()
    buttons = page.locator("[data-autosubmit-button]")
    assert buttons.count() >= 1 and not any(buttons.nth(i).is_visible() for i in range(buttons.count()))
    history = page.locator('input[name="enabled"][data-autosubmit]')
    page.locator(".switch").first.click()  # switch off, saves without a button
    page.wait_for_url("**/settings?history=1#history")
    assert page.locator("#history").is_visible() and not history.is_checked()
    page.locator(".switch").first.click()
    page.wait_for_load_state("load")
    assert history.is_checked()
    assert page.errors == []


def test_returning_to_the_app_reloads_stale_pages(server, page):
    """iOS home-screen app: when the page comes back from the cache it is reloaded, except on pages
    where something may be being edited."""
    restored = "window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))"
    page.goto(server["url"] + "/")
    page.evaluate("window.__old = true")
    with page.expect_navigation():
        page.evaluate(restored)
    assert page.evaluate("window.__old") is None
    page.goto(server["url"] + "/settings")
    page.evaluate("window.__old = true")
    page.evaluate(restored)
    page.wait_for_timeout(500)
    assert page.evaluate("window.__old") is True


@pytest.mark.parametrize("path", ["/", "/p/{pid}", "/settings", "/history", "/history?status=failed", "/statistics",
                                  "/trash", "/upload", "/about", "/account", "/history/{jid}/assign", "/view/{fid}/1"])
def test_nothing_is_unsaved_after_loading(server, page, path):
    """Otherwise pages would no longer refresh by themselves and Esc would no longer go back."""
    page.goto(server["url"] + path.format(**server))
    page.wait_for_load_state("networkidle")
    assert page.evaluate("unsaved()") is False


def test_unsaved_entries_survive_esc_and_reloading(server, page):
    """Typed but not saved: neither Esc nor an automatic reload may throw it away."""
    url = f"{server['url']}/p/{server['pid']}"
    page.goto(url)
    page.evaluate("window.__old = true")
    notes = page.locator("textarea[name=notes]")
    notes.fill("Noch nicht gespeichert")
    page.keyboard.press("Escape")                    # leaves the field
    assert page.evaluate("document.activeElement.tagName") == "BODY"
    page.keyboard.press("Escape")
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
    page.wait_for_timeout(500)
    assert page.url == url and page.evaluate("window.__old") is True
    assert notes.input_value() == "Noch nicht gespeichert"
    notes.fill("")                                   # nothing to lose any more: Esc goes back as usual
    page.keyboard.press("Escape")
    page.keyboard.press("Escape")
    page.wait_for_url(server["url"] + "/")


def test_esc_closes_menus_before_going_back(server, page, browser):
    """An open menu uses up the key, only the next Esc leaves the page."""
    url = f"{server['url']}/p/{server['pid']}"
    page.goto(url)
    page.locator("[data-nav-menu] button").first.click()
    assert page.locator("[data-nav-menu].is-open").count() == 1
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)
    assert page.locator("[data-nav-menu].is-open").count() == 0 and page.url == url
    page.keyboard.press("Escape")
    page.wait_for_url(server["url"] + "/")

    # 3D preview on the phone: Esc closes the options, only the next one leaves the preview
    context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True, locale="de-DE")
    try:
        phone = context.new_page()
        view = f"{server['url']}/view/{server['fid']}/1"
        phone.goto(view)
        phone.wait_for_load_state("networkidle")
        phone.locator("#options-toggle").click()
        phone.wait_for_selector("#viewer-side.is-open")
        phone.keyboard.press("Escape")
        phone.wait_for_timeout(300)
        assert phone.locator("#viewer-side.is-open").count() == 0 and phone.url == view
        phone.keyboard.press("Escape")
        phone.wait_for_url(lambda u: "/view/" not in u)
    finally:
        context.close()


def test_failed_upload_shows_the_reason_and_can_be_repeated(server, page):
    broken = {"name": "Kaputt.gcode.3mf", "mimeType": "application/octet-stream", "buffer": b"kein Zip"}
    page.goto(server["url"] + "/upload")
    page.evaluate("window.__old = true")
    for name in ("Kaputt.gcode.3mf", "Auch kaputt.gcode.3mf"):
        page.set_input_files("[data-file-input]", [{**broken, "name": name}])
        page.locator("[data-submit]").click()
        notice = page.locator(".upload > .notice li", has_text=name)
        notice.wait_for()
        assert page.locator(".upload > .notice").count() == 1
        assert page.locator("[data-submit]").is_enabled() and not page.locator("[data-progress]").is_visible()
        assert page.locator("[data-file-list] li").count() == 0
    assert page.evaluate("window.__old") is True     # still the same page, its menus keep working
    assert [e for e in page.errors if e.startswith("Fehler")] == []  # the browser itself logs the status 400


def test_removing_several_prints_mentions_their_timelapses(server, page):
    from app import store
    with store.connect() as con:
        con.execute("UPDATE print_jobs SET timelapse = 'job_1.mp4' WHERE job_key = 'b2'")
    try:
        page.goto(server["url"] + "/history?printer=X1C")
        questions = []
        page.on("dialog", lambda d: (questions.append(d.message), d.dismiss()))
        remove = page.locator("[data-bulk] button[type=submit]")
        page.locator("[data-bulk-item]:not([data-timelapse])").first.check()
        remove.click()
        page.locator("[data-bulk-item][data-timelapse]").check()
        remove.click()
        assert "Zeitraffer" not in questions[0]
        assert "Zeitraffer" in questions[1]
    finally:
        with store.connect() as con:
            con.execute("UPDATE print_jobs SET timelapse = NULL WHERE job_key = 'b2'")


def test_mobile_layout(server, browser):
    """Phone: flat header with menu button, nothing sticks out over the edge, preview fits the screen."""
    context = browser.new_context(viewport={"width": 375, "height": 740}, locale="de-DE", has_touch=True)
    pg = context.new_page()
    errors = []
    pg.on("pageerror", lambda exc: errors.append(str(exc)))
    try:
        for path in ("/", "/p/{pid}", "/history", "/statistics", "/settings", "/trash", "/upload"):
            pg.goto(server["url"] + path.format(**server))
            assert pg.evaluate("document.documentElement.scrollWidth") <= 375, path
            assert pg.locator(".topbar").bounding_box()["height"] < 130, path
        assert not pg.locator("#site-nav").is_visible()
        pg.locator("[data-menu-toggle]").click()
        assert pg.get_by_role("link", name="Einstellungen").is_visible()   # phone: no second menu
        assert not pg.locator(".nav-menu-btn").is_visible()
        pg.goto(server["url"] + "/")
        assert not pg.locator("select[name=material]").is_visible()
        pg.locator("[data-filter-toggle]").click()
        assert pg.locator("select[name=material]").is_visible()
        pg.goto(f"{server['url']}/view/{server['fid']}/1")
        stage = pg.locator(".viewer-stage").bounding_box()
        assert stage["y"] + stage["height"] < 740  # the controls below still peek out
        assert errors == []
    finally:
        context.close()


def test_long_names_do_not_widen_the_project_page(server, browser):
    """Long names without spaces (profiles, objects, plates) used to break the project page on phones."""
    import json
    from app import store
    long = "X" * 90
    with store.connect() as con:
        fid = server["fid"]
        old = con.execute("SELECT name, objects_json FROM plates WHERE file_id = ?", (fid,)).fetchone()
        con.execute("UPDATE plates SET name = ?, objects_json = ? WHERE file_id = ?",
                    (long, json.dumps(["Objekt_" + long]), fid))
    context = browser.new_context(viewport={"width": 390, "height": 844}, locale="de-DE")
    pg = context.new_page()
    try:
        pg.goto(f"{server['url']}/p/{server['pid']}")
        pg.evaluate("document.querySelectorAll('details').forEach(d => d.open = true)")
        assert pg.evaluate("document.documentElement.scrollWidth") <= 390
    finally:
        context.close()
        with store.connect() as con:
            con.execute("UPDATE plates SET name = ?, objects_json = ? WHERE file_id = ?", (*old, fid))


def test_language_and_theme_from_topbar(server, page):
    page.goto(server["url"] + "/")
    page.locator(".lang-menu:not(.style-menu) summary").click()
    page.locator('.lang-menu button[value="en"]').click()
    page.wait_for_load_state("load")
    assert page.locator("html").get_attribute("lang") == "en"
    page.locator(".nav-menu-btn").click()
    assert page.get_by_role("link", name="Settings").is_visible()
    page.locator(".theme-btn").click()  # system -> light
    page.wait_for_load_state("load")
    assert page.locator("html").get_attribute("data-theme") == "light"
    page.locator(".style-menu summary").click()
    page.locator('.style-menu button[value="werkbank"]').click()
    page.wait_for_load_state("load")
    assert page.locator("html").get_attribute("data-style") == "werkbank"
    assert page.locator('.style-menu button[value="auto"]').text_content().strip() == "Default (Classic)"
    assert page.errors == []


def test_language_and_style_on_phone(server, browser):
    """Phones: language and style are select fields in the expanded menu (iOS Safari does not
    open the menus there) and are applied right away; on wide screens the menus stay."""
    context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True, locale="de-DE")
    pg = context.new_page()
    try:
        pg.goto(server["url"] + "/")
        pg.locator("[data-menu-toggle]").tap()
        assert pg.locator(".lang-menu").first.is_hidden()
        with pg.expect_navigation():
            pg.locator("[data-pref-select] select[name=stil]").select_option("pinnwand")
        assert pg.locator("html").get_attribute("data-style") == "pinnwand"
        pg.locator("[data-menu-toggle]").tap()
        with pg.expect_navigation():
            pg.locator("[data-pref-select] select[name=sprache]").select_option("en")
        assert pg.locator("html").get_attribute("lang") == "en"
        assert pg.locator("html").get_attribute("data-style") == "pinnwand"  # the other choice stays
        pg.set_viewport_size({"width": 1280, "height": 800})
        assert pg.locator(".style-menu").is_visible() and pg.locator("[data-pref-select]").first.is_hidden()
    finally:
        context.clear_cookies()
        context.close()


def test_login_flow(server, page, monkeypatch):
    """With user accounts: login page, logging in, back to the target, own account, logging out."""
    from app import auth, store
    monkeypatch.setenv("AUTH", "on")
    user_id = auth.create_user("tester", "geheim-123", "admin")
    try:
        _login_flow(server, page)
    finally:
        with store.connect() as con:  # bypasses the last-admin protection in delete_user
            con.execute("DELETE FROM users WHERE id = ?", (user_id,))


def _login_flow(server, page):
    page.goto(server["url"] + "/settings")
    assert "/login" in page.url
    assert page.locator(".tb-right .settings-link").count() == 0  # no navigation before login
    page.fill('input[name="user"]', "tester")
    page.fill('input[name="password"]', "falsch")
    page.click('.login-form button[type="submit"]')
    assert "falsch" in page.locator(".login-form .flash").inner_text()
    # The page intentionally returns status 401, which Chrome reports in the console
    assert all("401" in e for e in page.errors), page.errors
    page.errors.clear()
    page.fill('input[name="password"]', "geheim-123")
    page.click('.login-form button[type="submit"]')
    page.wait_for_url("**/settings")
    page.click('a[href="#users"]')
    assert page.locator("#users .printer-name", has_text="tester").is_visible()
    assert not page.locator(".account-link").is_visible()   # inside the menu on the right
    page.click(".nav-menu-btn")
    page.click(".account-link")
    page.wait_for_url("**/account")
    assert page.locator(".device-current").is_visible()
    page.click(".nav-menu-btn")
    page.click('form[action="/logout"] button')
    page.wait_for_url("**/login")
    assert page.errors == []


def test_plate_versions_can_be_filtered(server, page):
    """Re-sliced (different layer height): pick the version above the plate strip, newest by default."""
    import os
    import shutil
    from make_sample import make

    from app import store
    folder = store.LIBRARY_DIR / "Eevee"
    folder.mkdir()
    plate = {"sec": 600, "layers": 5, "fil": [(1, "#C29572FF", 3.0)]}
    files = {"Eevee_plate_2.gcode.3mf": (2, 1_790_000_000, "0.2"), "Eevee_plate_3.gcode.3mf": (3, 1_790_000_100, "0.2"),
             "Eevee_plate_2 (2).gcode.3mf": (2, 1_790_600_000, "0.16")}
    for name, (idx, stamp, _) in files.items():
        make(folder / name, [{**plate, "idx": idx}])
        os.utime(folder / name, (stamp, stamp))
    try:
        store.scan(wait=True)
        with store.connect() as con:
            for name, (_, _, layer) in files.items():
                con.execute("UPDATE files SET layer_height = ? WHERE path = ?", (layer, f"Eevee/{name}"))
            pid = con.execute("SELECT id FROM projects WHERE name = 'Eevee'").fetchone()[0]
        page.goto(f"{server['url']}/p/{pid}")
        chips = page.locator("[data-version-filter] button")
        assert chips.all_inner_texts() == ["0,16 mm", "0,20 mm", "Alle Fassungen"]
        visible = lambda: page.locator(".plate-strip > li:visible .strip-title").all_inner_texts()  # noqa: E731
        assert visible() == ["Platte 2"]                       # newest version: only 0.16 mm
        chips.nth(1).click()
        assert visible() == ["Platte 2", "Platte 3"]
        assert page.locator("section.file:visible").count() == 1
        chips.nth(2).click()
        assert len(visible()) == 3
    finally:
        shutil.rmtree(folder)
        store.scan(wait=True)


def test_pages_run_under_csp(server, browser):
    """All pages including the 3D preview run under the Content-Security-Policy without a single violation."""
    context = browser.new_context(viewport={"width": 1280, "height": 800}, locale="de-DE")
    pg = context.new_page()
    problems = []
    pg.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
    pg.on("pageerror", lambda e: problems.append(str(e)))
    for path in ("/", "/p/{pid}", "/settings", "/history", "/statistics", "/upload", "/about"):
        response = pg.goto(server["url"] + path.format(**server))
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert "'unsafe-inline'" not in response.headers["content-security-policy"]
        assert response.headers["x-content-type-options"] == "nosniff"
        # Computed colours and bars arrive via data-css and element.style despite the CSP
        if path == "/":
            assert "linear-gradient" in pg.evaluate(
                "getComputedStyle(document.querySelector('.strand')).backgroundImage")
        if path == "/p/{pid}":
            assert pg.evaluate("getComputedStyle(document.querySelector('.swatch')).backgroundColor") not in (
                "", "rgba(0, 0, 0, 0)")
    pg.goto(f"{server['url']}/view/{server['fid']}/1")
    pg.wait_for_selector("#viewer-panel:not([hidden])", timeout=60_000)   # import map, modules, worker, WebGL
    context.close()
    assert problems == [], problems


def test_pages_notice_when_printer_sync_is_done(server, page):
    """After „Von Druckern holen“ or saving the printers, the page reloads as soon as the sync is
    done, even without new files (otherwise „wird abgefragt“ would remain, or the status stay gray)."""
    import time

    from app import printer_import
    before = printer_import.state["last_run"]
    try:
        for path in ("/?printers=1", "/settings?printers=1#printers"):
            page.goto(server["url"] + path)
            printer_import.state["last_run"] = time.time() + 5     # sync done, nothing new
            page.wait_for_url(lambda url: "printers=1" not in url, timeout=15_000)
            printer_import.state["last_run"] = before
    finally:
        printer_import.state["last_run"] = before


def test_several_prints_at_once(server, page, monkeypatch):
    """Several simultaneous prints: the title bar shows the one finishing next, "+1" expands
    the list, the tab shows the count, the tile shows both prints of the same project."""
    import time

    from app import print_history, store
    monkeypatch.setenv("PRINT_HISTORY", "true")
    a = {"name": "P1S", "id": "S", "kind": "bambu"}
    b = {"name": "K1", "id": "moonraker:k1", "kind": "moonraker"}
    with store.connect() as con:
        for pr, name in (("S", "P1S"), ("moonraker:k1", "K1")):
            con.execute("INSERT INTO printer_files (printer, remote_name, size, remote_date, local_path, printer_name, "
                        "imported) VALUES (?, 'Zylinder.gcode.3mf', 1, '', 'Zylinder.gcode.3mf', ?, ?)",
                        (pr, name, time.time()))
    try:
        print_history.record(a, "m1", "running", remote_name="Zylinder.gcode.3mf", progress=20, remaining_s=3600)
        print_history.record(b, "m2", "running", remote_name="Zylinder.gcode.3mf", progress=80, remaining_s=300)
        page.goto(server["url"] + "/")
        assert page.locator("[data-live-text]").inner_text().startswith("K1")       # finishes first
        badge = page.locator("[data-live-project]").inner_text()
        assert "2×" in badge and "80 %" in badge and "20 %" in badge
        page.wait_for_function("document.title.startsWith('2 Drucke · nächster 80 %')", timeout=5_000)
        assert not page.locator("[data-live-list]").is_visible()
        page.locator("[data-live-more]").click()
        items = page.locator("[data-live-list] a")
        assert items.count() == 2 and items.nth(1).inner_text().startswith("P1S")
        page.keyboard.press("Escape")
        assert not page.locator("[data-live-list]").is_visible()
    finally:
        with store.connect() as con:
            con.execute("DELETE FROM print_jobs WHERE job_key IN ('m1', 'm2')")
            con.execute("DELETE FROM printer_files WHERE remote_name = 'Zylinder.gcode.3mf' AND printer IN ('S', 'moonraker:k1')")


def test_history_filter_select_all_and_remove(server, page, monkeypatch):
    """Test prints of one printer: filter, select all, remove them in one go."""
    import time

    from app import print_history, store
    monkeypatch.setenv("PRINT_HISTORY", "true")
    test_printer = {"name": "OctoPi", "id": "octoprint:t", "kind": "octoprint"}
    for i in range(3):
        print_history.record(test_printer, f"t{i}", "cancelled", remote_name="test.gcode",
                             started=time.time() - 600 - i, ended=time.time() - 500)
    try:
        page.goto(server["url"] + "/history")
        assert not page.locator("[data-bulk]").is_visible()
        assert not page.locator(".history-filters [data-autosubmit-button]").is_visible()  # selects send by themselves
        page.select_option(".history-filters select[name=printer]", "OctoPi")
        page.wait_for_url("**/history?printer=OctoPi*")
        assert page.locator("[data-bulk-item]").count() == 3
        page.locator("[data-bulk-item]").first.check()
        assert page.locator("[data-bulk-count]").inner_text() == "1 Druck ausgewählt"
        assert page.locator("[data-bulk-all]").evaluate("e => e.indeterminate")
        page.locator("[data-bulk-all]").check()
        assert page.locator("[data-bulk-count]").inner_text() == "3 Drucke ausgewählt"
        questions = []
        page.once("dialog", lambda d: (questions.append(d.message), d.accept()))
        page.locator("[data-bulk] button[type=submit]").click()
        page.wait_for_url("**jobs_deleted=3*")
        assert questions[0].startswith("3 Drucke aus dem Verlauf entfernen?")
        assert "3 Drucke aus dem Verlauf entfernt." in page.locator(".flash").first.inner_text()
        assert print_history.count("OctoPi") == 0 and print_history.count("P1S") == 1  # other prints stay
        assert not page.errors, page.errors
    finally:
        with store.connect() as con:
            con.execute("DELETE FROM print_jobs WHERE printer = 'octoprint:t'")


def test_overview_tile_shows_print_progress(server, page, monkeypatch):
    """The running print's percentage on the tile keeps updating without reloading."""
    import time

    from app import print_history, store
    monkeypatch.setenv("PRINT_HISTORY", "true")
    printer = {"name": "P1S", "id": "S", "kind": "bambu"}
    with store.connect() as con:
        con.execute("INSERT INTO printer_files (printer, remote_name, size, remote_date, local_path, printer_name, "
                    "imported) VALUES ('S', 'Zylinder.gcode.3mf', 1, '', 'Zylinder.gcode.3mf', 'P1S', ?)", (time.time(),))
    try:
        print_history.record(printer, "live1", "running", remote_name="Zylinder.gcode.3mf", progress=10)
        page.clock.install()
        page.goto(server["url"] + "/")
        badge = page.locator("[data-live-project]")
        assert "10 %" in badge.inner_text()
        page.wait_for_function("document.title.startsWith('10 % · ')", timeout=5_000)  # in the tab too
        print_history.record(printer, "live1", "running", remote_name="Zylinder.gcode.3mf", progress=55)
        page.clock.run_for(16_000)
        page.wait_for_function("document.querySelector('[data-live-project]').textContent.includes('55')",
                               timeout=5_000)
        pid = page.locator("[data-live-project]").get_attribute("data-live-project")
        page.goto(f"{server['url']}/p/{pid}")                      # project page: print list
        assert "55 %" in page.locator(".job-status[data-live-job]").inner_text()
        assert "55 %" in page.locator(".live-banner [data-live-job]").inner_text()   # box above the plates
        assert page.locator(".live-banner a").get_attribute("href").startswith("/live/")
        print_history.record(printer, "live1", "running", remote_name="Zylinder.gcode.3mf", progress=70)
        page.clock.run_for(16_000)
        page.wait_for_function("[...document.querySelectorAll('[data-live-job]')]"
                               ".every((el) => el.textContent.includes('70'))", timeout=5_000)
        print_history.record(printer, "live1", "completed", remote_name="Zylinder.gcode.3mf")  # end without progress
        page.clock.run_for(16_000)
        page.wait_for_function("!document.querySelector('[data-live-job]')", timeout=5_000)   # reloaded
    finally:
        with store.connect() as con:
            con.execute("DELETE FROM print_jobs WHERE job_key = 'live1'")
            con.execute("DELETE FROM printer_files WHERE remote_name = 'Zylinder.gcode.3mf' AND printer = 'S'")


def test_overview_shows_new_files_by_itself(server, page):
    """New prints from the printer (here: new file + scan) appear without a manual reload;
    if something is currently selected, only a notice appears."""
    from make_sample import make

    from app import store
    page.goto(server["url"] + "/?printers=1")                    # after „Von Druckern holen“: check quickly
    new = store.LIBRARY_DIR / "Frisch_vom_Drucker.gcode.3mf"
    make(new, [{"idx": 1, "sec": 300, "layers": 3, "fil": [(1, "#3A7BD5FF", 2.0)]}])
    try:
        store.scan(wait=True)
        page.wait_for_selector("text=Frisch vom Drucker", timeout=15_000)
        assert "printers=1" not in page.url                       # notice „wird abgefragt“ disappears
        page.goto(server["url"] + "/?printers=1")
        page.locator("[data-bulk-item]").first.check()            # selection must not get lost
        new.unlink()
        store.scan(wait=True)
        page.wait_for_selector("[data-library-changed]:not([hidden])", timeout=15_000)
        assert page.locator("[data-bulk-item]").first.is_checked()
    finally:
        new.unlink(missing_ok=True)
        store.scan(wait=True)
