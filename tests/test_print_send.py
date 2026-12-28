"""Print a sliced plate again (print_send, routes_print)."""
import json

import pytest
from fastapi.testclient import TestClient

from app import print_history as ph
from app import print_send as ps
from app import printer_import as pi
from app import store

P2S = {"name": "P2S", "id": "22E00A000000001", "code": "x", "ip": "192.0.2.20", "kind": "bambu", "source": "env"}

AMS = {"ams": {"ams": [{"id": "0", "tray": [
    {"id": "0", "tray_type": "PLA", "tray_color": "6F5034FF", "tray_sub_brands": "PLA Basic"},
    {"id": "1", "tray_type": "PLA", "tray_color": "FFFFFFFF", "tray_sub_brands": "PLA Basic"},
    {"id": "2", "tray_type": "PETG", "tray_color": "000000FF", "tray_sub_brands": "PETG HF"},
    {"id": "3", "tray_type": ""},  # empty tray
]}, {"id": "128", "tray": [{"id": "0", "tray_type": "TPU", "tray_color": "FF0000FF"}]}]}}


class FakeFtp:
    def __init__(self):
        self.stored = {}

    def storbinary(self, cmd, fh, blocksize=None):
        self.stored[cmd] = fh.read()

    def quit(self):
        pass

    def close(self):
        pass


class FakeClient:
    def __init__(self, replies, answer=None):
        self.sent, self.replies, self.answer = [], replies, answer

    def publish(self, topic, payload):
        self.sent.append((topic, json.loads(payload)))
        if self.answer is not None:  # the printer answers right away
            seq = json.loads(payload)["print"]["sequence_id"]
            self.replies[seq] = {"sequence_id": seq, **self.answer}

        class Info:
            rc = 0
        return Info()


class FakeWatcher:
    def __init__(self, state, answer=None):
        self.tracker = type("T", (), {"state": state})()
        self.replies = {}
        self.client = FakeClient(self.replies, answer)


@pytest.fixture
def printer(lib, monkeypatch):
    """P2S configured, MQTT state idle with an AMS, uploads go to FakeFtp; the printer accepts."""
    monkeypatch.setattr(pi, "load_printers", lambda: [P2S])
    monkeypatch.setattr(ps, "REPLY_WAIT", 0.3)
    monkeypatch.setenv("PRINT_SEND", "true")
    watcher = FakeWatcher({"gcode_state": "IDLE", **AMS}, answer={"command": "project_file", "result": "success"})
    monkeypatch.setitem(ph._watchers, P2S["id"], ((), watcher))
    ftp = FakeFtp()
    monkeypatch.setattr(pi, "_connect", lambda p: ftp)
    return watcher, ftp


@pytest.fixture
def plate(lib, sample):
    path = lib / "Vase" / "Vase mit Henkel.gcode.3mf"
    path.parent.mkdir()
    sample(path, [{"idx": 1, "sec": 3600, "layers": 50, "fil": [(1, "#FFFFFF", 30.0), (2, "#6F5034", 5.0)]},
                  {"idx": 2, "sec": 600, "layers": 10, "fil": [(1, "#FFFFFF", 4.0)]}],
           types=("PLA", "PLA"), colours=("#FFFFFFFF", "#6F5034FF"), printer="Bambu Lab P2S")
    store.scan(wait=True)
    with store.connect() as con:
        return con.execute("SELECT id, project_id FROM files").fetchone()


def test_trays_flat_slots_and_empty_trays():
    trays = ps.trays(AMS)
    assert [(t["slot"], t["type"], t["color"]) for t in trays] == [
        (0, "PLA", "#6F5034"), (1, "PLA", "#FFFFFF"), (2, "PETG", "#000000"), (16, "TPU", "#FF0000")]


def test_suggest_matches_type_and_closest_colour():
    filaments = [{"slot": 1, "type": "PLA", "color": "#FAFAFA", "used_g": 30},
                 {"slot": 2, "type": "PLA", "color": "#704f30", "used_g": 5},
                 {"slot": 3, "type": "ABS", "color": "#000000", "used_g": 1}]
    assert ps.suggest(filaments, ps.trays(AMS)) == {1: 1, 2: 0, 3: None}


def test_suggest_keeps_the_tray_with_the_exact_colour():
    loaded = [{"slot": 0, "type": "PLA", "color": "#F2C94C"}, {"slot": 2, "type": "PLA", "color": "#FF0000"}]
    # slot 2 needs more filament and is closer to yellow than to red, but yellow belongs to slot 1
    filaments = [{"slot": 1, "type": "PLA", "color": "#F2C94C", "used_g": 3.0},
                 {"slot": 2, "type": "PLA", "color": "#2D9C74", "used_g": 3.6}]
    assert ps.suggest(filaments, loaded) == {1: 0, 2: 2}
    # the same colour twice in the file, once in the AMS: both use that tray instead of the red one
    filaments[1]["color"] = "#F2C94C"
    assert ps.suggest(filaments, loaded) == {1: 0, 2: 0}
    # more filaments than trays: the closest one is used again
    third = {"slot": 3, "type": "PLA", "color": "#EE1111", "used_g": 1}
    assert ps.suggest([filaments[0], {**filaments[1], "color": "#FF0000"}, third], loaded) == {1: 0, 2: 2, 3: 2}


def test_model_from_serial_number():
    assert ps.model("22E00A000000001") == "Bambu Lab P2S" and ps.model("SER1") is None
    assert ps.model_match("01P00A1", "Bambu Lab P1S") == "same"
    assert ps.model_match("00M00A1", "Bambu Lab P1S") == "similar"  # interchangeable in Bambu Studio
    assert ps.model_match("03000A1", "Bambu Lab P1S") == "other"
    assert ps.model_match("SER1", "Bambu Lab P1S") is None and ps.model_match("03000A1", "") is None
    assert ps.model_match("03000A1", "O1C") is None  # only an internal code: nothing to compare
    mini, x1c, new = {"id": "03000A1"}, {"id": "00M00A1"}, {"id": "99900A1"}
    assert ps.best_printer([mini, x1c], "Bambu Lab P1S") is x1c
    assert ps.best_printer([mini, new], "Bambu Lab P1S") is new  # unknown model: better than a wrong one
    assert ps.best_printer([mini, x1c], "") is mini and ps.best_printer([], "Bambu Lab P1S") is None


def test_command_for_new_and_old_models():
    new = ps.command(P2S["id"], "Vase.gcode.3mf", 2, {1: 1, 2: 16})["print"]
    assert new["url"] == "ftp:///Vase.gcode.3mf" and new["param"] == "Metadata/plate_2.gcode"
    assert new["use_ams"] is True and new["ams_mapping"] == [1, 16]
    assert new["ams_mapping2"] == [{"ams_id": 0, "slot_id": 1}, {"ams_id": 128, "slot_id": 0}]
    old = ps.command("01P00A123456789", "Vase.gcode.3mf", 1, {1: ps.EXTERNAL})["print"]
    assert old["url"] == "file:///sdcard/Vase.gcode.3mf" and old["use_ams"] is False and old["ams_mapping"] == []


def test_remote_name_is_safe():
    assert ps.remote_name("Vase/Vase mit Henkel (v2).gcode.3mf") == "Vase_mit_Henkel_v2.gcode.3mf"
    assert ps.remote_name("../../etc/passwd.gcode.3mf") == "passwd.gcode.3mf"
    assert ps.remote_name("花瓶.gcode.3mf", 12) == "plateshelf_12.gcode.3mf"


def test_send_uploads_and_starts(plate, printer):
    watcher, ftp = printer
    name = ps.send(P2S, plate["id"], 1, {1: 1, 2: 0})
    assert name == "Vase_mit_Henkel.gcode.3mf" and list(ftp.stored) == ["STOR /Vase_mit_Henkel.gcode.3mf"]
    topic, payload = watcher.client.sent[0]
    assert topic == f"device/{P2S['id']}/request"
    assert payload["print"]["command"] == "project_file" and payload["print"]["ams_mapping"] == [1, 0]


def test_send_refuses_busy_printer_and_missing_slot(plate, printer):
    watcher, ftp = printer
    with pytest.raises(ps.UserError, match="Fach"):
        ps.send(P2S, plate["id"], 1, {1: 1})
    watcher.tracker.state["gcode_state"] = "RUNNING"
    with pytest.raises(ps.UserError, match="beschäftigt"):
        ps.send(P2S, plate["id"], 1, {1: 1, 2: 0})
    with pytest.raises(ps.UserError, match="externe Spule"):
        watcher.tracker.state["gcode_state"] = "IDLE"
        ps.send(P2S, plate["id"], 1, {1: ps.EXTERNAL, 2: 0})
    assert not ftp.stored and not watcher.client.sent


def test_page_and_start(plate, printer, monkeypatch):
    from app import main
    watcher, _ = printer
    monkeypatch.setenv("SCAN_INTERVAL", "3600")
    with TestClient(main.app) as client:
        project = client.get(f"/p/{plate['project_id']}").text
        assert f'href="/print/{plate["id"]}/1"' in project
        page = client.get(f"/print/{plate['id']}/1").text
        assert "Platte 1 drucken" in page and 'name="slot_1"' in page and "Druck starten" in page
        # without confirming the empty bed nothing is sent
        r = client.post(f"/print/{plate['id']}/1", data={"printer": P2S["id"], "slot_1": "1", "slot_2": "0"})
        assert r.status_code == 200 and "Druckbett leer" in r.text and not watcher.client.sent
        r = client.post(f"/print/{plate['id']}/1", follow_redirects=False,
                        data={"printer": P2S["id"], "slot_1": "1", "slot_2": "0", "bed_clear": "1", "bed_leveling": "1"})
        assert r.status_code == 303 and "print_started=1" in r.headers["location"]
        assert watcher.client.sent[0][1]["print"]["bed_leveling"] is True


def test_viewers_may_not_print():
    from app.web import allowed
    assert not allowed("viewer", "GET", "/print/1/1")
    assert allowed("user", "POST", "/print/1/1")


def test_refused_start_command_is_reported(plate, printer):
    watcher, _ = printer
    # what a P2S without developer mode answered on 2026-10-29
    watcher.client.answer = {"command": "project_file", "result": "failed", "reason": "mqtt message verify failed",
                             "err_code": 84033543, "is_from_mqtt": True}
    with pytest.raises(ps.UserError, match="Entwicklermodus"):
        ps.send(P2S, plate["id"], 1, {1: 1, 2: 0})
    watcher.client.answer = {"command": "project_file", "result": "failed", "reason": "sdcard busy"}
    with pytest.raises(ps.UserError, match="sdcard busy"):
        ps.send(P2S, plate["id"], 1, {1: 1, 2: 0})
    watcher.client.answer = None  # no answer at all: counts as accepted
    assert ps.send(P2S, plate["id"], 1, {1: 1, 2: 0})


def test_page_points_out_a_different_colour(plate, printer, monkeypatch):
    from app import main
    watcher, _ = printer
    # only a brown PLA loaded, the plate wants white and brown
    watcher.tracker.state["ams"] = {"ams": [{"id": "0", "tray": [{"id": "0", "tray_type": "PLA", "tray_color": "6F5034FF"}]}]}
    monkeypatch.setenv("SCAN_INTERVAL", "3600")
    with TestClient(main.app) as client:
        page = client.get(f"/print/{plate['id']}/1").text
    assert page.count("Farbe weicht ab") == 1


def test_busy_printer_shows_the_running_print(plate, printer, monkeypatch):
    from app import main
    watcher, _ = printer
    watcher.tracker.state.update(gcode_state="RUNNING", subtask_name="Benchy", mc_percent=42, mc_remaining_time=25)
    monkeypatch.setenv("SCAN_INTERVAL", "3600")
    with TestClient(main.app) as client:
        page = client.get(f"/print/{plate['id']}/1").text
    assert "druckt gerade „Benchy“: 42 %, noch 25 min" in page and 'type="submit" disabled' in page


def test_print_button_greyed_out_while_printing(plate, printer, monkeypatch):
    from app import main
    watcher, _ = printer
    monkeypatch.setenv("SCAN_INTERVAL", "3600")
    with TestClient(main.app) as client:
        assert f'href="/print/{plate["id"]}/1"' in client.get(f"/p/{plate['project_id']}").text
        watcher.tracker.state["gcode_state"] = "RUNNING"
        page = client.get(f"/p/{plate['project_id']}").text
        assert f'href="/print/{plate["id"]}/1"' not in page and "is-disabled" in page


def test_off_by_default(plate, printer, monkeypatch):
    from app import main
    monkeypatch.delenv("PRINT_SEND")
    monkeypatch.setenv("SCAN_INTERVAL", "3600")
    with TestClient(main.app) as client:
        assert "/print/" not in client.get(f"/p/{plate['project_id']}").text
        assert client.get(f"/print/{plate['id']}/1").status_code == 404
        assert "Drucken aus PlateShelf erlauben" in client.get("/settings").text
        client.post("/settings/print-send", data={"send_enabled": "1"})
        assert ps.enabled() and f'href="/print/{plate["id"]}/1"' in client.get(f"/p/{plate['project_id']}").text


def test_send_handles_ftp_connect_error_and_concurrent_start(plate, printer, monkeypatch):
    import threading
    from app import main

    def fail_connect(_printer):
        raise TimeoutError("printer unreachable")

    monkeypatch.setattr(pi, "_connect", fail_connect)
    with pytest.raises(ps.UserError, match="nicht auf den Drucker laden"):
        ps.send(P2S, plate["id"], 1, {1: 1, 2: 0})

    # HTTP route shows the error instead of 500
    monkeypatch.setenv("SCAN_INTERVAL", "3600")
    with TestClient(main.app) as client:
        r = client.post(f"/print/{plate['id']}/1",
                        data={"printer": P2S["id"], "slot_1": "1", "slot_2": "0", "bed_clear": "1"})
        assert r.status_code == 200 and "nicht auf den Drucker laden" in r.text

    # Concurrent send on the same printer is rejected cleanly
    entered, release = threading.Event(), threading.Event()

    class SlowFtp(FakeFtp):
        def storbinary(self, cmd, fh, blocksize=None):
            entered.set()
            release.wait(5)
            super().storbinary(cmd, fh, blocksize)

    monkeypatch.setattr(pi, "_connect", lambda _p: SlowFtp())
    t = threading.Thread(target=ps.send, args=(P2S, plate["id"], 1, {1: 1, 2: 0}))
    t.start()
    assert entered.wait(2)
    try:
        with pytest.raises(ps.UserError, match="beschäftigt"):
            ps.send(P2S, plate["id"], 1, {1: 1, 2: 0})
    finally:
        release.set()
        t.join(5)


def test_print_form_ignores_error_query_and_bad_slot_values(plate, printer, monkeypatch):
    from app import main
    monkeypatch.setenv("SCAN_INTERVAL", "3600")
    with TestClient(main.app) as client:
        page = client.get(f"/print/{plate['id']}/1?error=Gefälschte+Meldung").text
        assert "Gefälschte Meldung" not in page
        r = client.post(f"/print/{plate['id']}/1",
                        data={"printer": P2S["id"], "slot_1": "--1", "slot_2": "abc", "bed_clear": "1"})
        assert r.status_code == 200 and "Fach" in r.text


def _other_model(fid):
    with store.connect() as con:
        con.execute("UPDATE files SET printer = 'Bambu Lab A1 mini' WHERE id = ?", (fid,))


def test_file_for_another_model_needs_confirmation(plate, printer, monkeypatch):
    from app import main
    watcher, ftp = printer
    with TestClient(main.app) as client:
        page = client.get(f"/print/{plate['id']}/1").text
        assert "Gesliced für" in page and "Bambu Lab P2S" in page and 'name="other_model"' not in page
        _other_model(plate["id"])
        page = client.get(f"/print/{plate['id']}/1").text
        assert "für Bambu Lab A1 mini gesliced, P2S ist aber ein Bambu Lab P2S" in page and 'name="other_model"' in page
        data = {"printer": P2S["id"], "slot_1": "1", "slot_2": "0", "bed_clear": "1"}
        r = client.post(f"/print/{plate['id']}/1", data=data)
        assert r.status_code == 200 and "Bitte bestätige, dass du sie trotzdem" in r.text
        assert not ftp.stored and not watcher.client.sent
        r = client.post(f"/print/{plate['id']}/1", data={**data, "other_model": "1"}, follow_redirects=False)
        assert r.status_code == 303 and watcher.client.sent


def test_printer_the_file_was_sliced_for_is_preselected(plate, printer, monkeypatch):
    from app import main
    mini = {**P2S, "name": "Kleiner", "id": "03000A000000001"}
    monkeypatch.setattr(pi, "load_printers", lambda: [mini, P2S])
    with TestClient(main.app) as client:
        page = client.get(f"/print/{plate['id']}/1").text
        assert f'<option value="{P2S["id"]}" selected>P2S</option>' in page
        assert f'<option value="{mini["id"]}" >Kleiner (Bambu Lab A1 mini)</option>' in page
        assert f'<option value="{mini["id"]}" selected>' in client.get(f"/print/{plate['id']}/1?printer={mini['id']}").text


class SdCard(FakeFtp):
    """FakeFtp that also lists and returns what was stored, like the printer's SD card."""

    def __init__(self, files=None):
        super().__init__()
        self.files = files or {}  # name -> (content, date)

    def storbinary(self, cmd, fh, blocksize=None):
        super().storbinary(cmd, fh, blocksize)
        self.files[cmd.removeprefix("STOR /")] = (self.stored[cmd], "Dec 28 20:00")

    def retrlines(self, cmd, cb):
        if cmd != "LIST /":
            import ftplib
            raise ftplib.error_perm("550")
        for name, (content, date) in self.files.items():
            cb(f"-rwxr-xr-x    1 103      107  {len(content):>12} {date} {name}")

    def retrbinary(self, cmd, cb, blocksize=8192):
        cb(self.files[cmd.removeprefix("RETR /")][0])


def _files():
    with store.connect() as con:
        return sorted(r["path"] for r in con.execute("SELECT path FROM files WHERE missing = 0"))


def _jobs():
    with store.connect() as con:
        return [r["local_path"] for r in con.execute("SELECT local_path FROM print_jobs ORDER BY id")]


def test_sent_file_is_not_imported_back(lib, sample, printer):
    """Print again: the file on the printer is the library file, not a new project."""
    path = "Mein Würfel.gcode.3mf"
    sample(lib / path, [{"idx": 1, "sec": 60, "layers": 2, "fil": [(1, "#FFFFFFFF", 1.0)]}], printer="Bambu Lab P2S")
    store.scan(wait=True)
    with store.connect() as con:
        fid = con.execute("SELECT id FROM files").fetchone()["id"]
    card = SdCard()
    assert ps.send(P2S, fid, 1, {1: 1}, connect=lambda _p: card) == "Mein_W_rfel.gcode.3mf"
    # the printer reports the start: matched to the library file right away
    ph.record(P2S, "1", "running", remote_name="Mein_W_rfel", plate=1)
    assert _jobs() == [path]
    for _ in range(2):
        assert pi.sync_printer(P2S, connect=lambda _p: card)["new"] == 0
        store.scan(wait=True)
        ph.link_pending()
    assert _files() == [path] and _jobs() == [path]
    # it still counts as uploaded, not as fetched from the printer
    assert pi.origin_for([path]) == {}
    with store.connect() as con:
        assert pi.printer_labels(con) == {}
    # Bambu Studio sends something else under the same name later: fetched, the old print keeps its file
    other = lib.parent / "other.gcode.3mf"
    sample(other, [{"idx": 1, "sec": 99, "layers": 3, "fil": [(1, "#FFFFFFFF", 2.0)]}], printer="Bambu Lab P2S")
    card.files["Mein_W_rfel.gcode.3mf"] = (other.read_bytes(), "Dec 28 21:00")
    assert pi.sync_printer(P2S, connect=lambda _p: card)["updated"] == 1
    store.scan(wait=True)
    ph.link_pending()
    assert _files() == ["From printer/P2S/Mein_W_rfel.gcode.3mf", path] and _jobs() == [path]


def test_sent_import_stays_an_import(lib, sample, printer):
    src = lib.parent / "src.gcode.3mf"
    sample(src, [{"idx": 1, "sec": 60, "layers": 2, "fil": [(1, "#FFFFFFFF", 1.0)]}], printer="Bambu Lab P2S")
    card = SdCard({"Vase.gcode.3mf": (src.read_bytes(), "Jan 18  2026")})
    pi.sync_printer(P2S, connect=lambda _p: card)
    store.scan(wait=True)
    path = "From printer/P2S/Vase.gcode.3mf"
    ph.record(P2S, "1", "completed", remote_name="Vase", plate=1)
    with store.connect() as con:
        fid = con.execute("SELECT id FROM files").fetchone()["id"]
    assert ps.send(P2S, fid, 1, {1: 1}, connect=lambda _p: card) == "Vase.gcode.3mf"
    ph.record(P2S, "2", "running", remote_name="Vase", plate=1)
    result = pi.sync_printer(P2S, connect=lambda _p: card)  # new date on the card, same file
    store.scan(wait=True)
    assert result["new"] == result["updated"] == 0 and _files() == [path] and _jobs() == [path, path]
    with store.connect() as con:
        assert pi.printer_labels(con) == {path: "P2S"}


def test_upload_in_progress_is_not_fetched(lib, sample, printer):
    undo = pi.remember_sent(P2S, "Vase.gcode.3mf", 1000, "Vase.gcode.3mf")
    card = SdCard({"Vase.gcode.3mf": (b"half", "Dec 28 20:00")})
    assert pi.sync_printer(P2S, connect=lambda _p: card)["new"] == 0 and not (lib / "From printer").exists()
    undo()
    with store.connect() as con:
        assert not con.execute("SELECT 1 FROM printer_files").fetchone()


def test_failed_upload_leaves_no_trace(plate, printer):
    class Broken(FakeFtp):
        def storbinary(self, cmd, fh, blocksize=None):
            raise OSError("connection lost")

    with pytest.raises(ps.UserError, match="nicht auf den Drucker laden"):
        ps.send(P2S, plate["id"], 1, {1: 1, 2: 0}, connect=lambda _p: Broken())
    with store.connect() as con:
        assert not con.execute("SELECT 1 FROM printer_files").fetchone()


def test_different_files_never_share_a_name_on_the_printer(lib, sample, printer):
    for i, name in enumerate(("A/Vase.gcode.3mf", "B/vase.gcode.3mf", "花瓶.gcode.3mf", "Чашка.gcode.3mf")):
        (lib / name).parent.mkdir(exist_ok=True)
        sample(lib / name, [{"idx": 1, "sec": 60 + i, "layers": 2, "fil": [(1, "#FFFFFFFF", 1.0)]}], printer="Bambu Lab P2S")
    store.scan(wait=True)
    with store.connect() as con:
        ids = [r["id"] for r in con.execute("SELECT id FROM files ORDER BY path")]
    card = SdCard()
    names = [ps.send(P2S, fid, 1, {1: 1}, connect=lambda _p: card) for fid in ids]
    assert len({n.lower() for n in names}) == 4 and names[0] == "Vase.gcode.3mf"
    assert [ps.send(P2S, fid, 1, {1: 1}, connect=lambda _p: card) for fid in ids] == names  # the same again next time
