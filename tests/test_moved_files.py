"""Files and folders renamed or moved outside PlateShelf, and moving the last file of a project (store, photos)."""
import shutil
import time

from app import photos, print_history, projects, store

ONE_PLATE = [{"idx": 1, "sec": 60, "layers": 2, "fil": [(1, "#FFFFFFFF", 1.0)]}]


def _plates(seconds):
    return [{**ONE_PLATE[0], "sec": seconds}]


def _projects():
    """Visible projects: name -> (notes, tags, status, prints, files)."""
    with store.connect() as con:
        return {p["name"]: (p["notes"], p["tags"], p["status"], p["prints"], sorted(f["path"] for f in p["files"]))
                for p in projects.load_projects(con)}


def _printed_project(lib, sample, path="Alt/Vase.gcode.3mf"):
    """Library with one file that has notes, tags, a status and a finished print."""
    (lib / path).parent.mkdir(exist_ok=True)
    sample(lib / path, ONE_PLATE)
    store.scan(wait=True)
    with store.connect() as con:
        con.execute("UPDATE projects SET notes = 'wichtig', tags = 'deko', status = 'gedruckt'")
    print_history.record({"id": "SER1", "name": "P2S"}, "1", "completed", remote_name="Vase", plate=1,
                         started=time.time() - 7200, ended=time.time() - 3600)
    with store.connect() as con:
        con.execute("UPDATE print_jobs SET local_path = ?", (path,))
        return con.execute("SELECT id, project_id FROM files").fetchone()


def test_renamed_folder_keeps_the_project(lib, sample):
    before = _printed_project(lib, sample)
    folder = photos.folder_for("dir:alt")
    folder.mkdir(parents=True)
    (folder / "0123456789ab.jpg").write_bytes(b"x")
    (lib / "Alt").rename(lib / "Neu")
    store.scan(wait=True)
    assert _projects() == {"Neu": ("wichtig", "deko", "gedruckt", 1, ["Neu/Vase.gcode.3mf"])}
    with store.connect() as con:
        assert dict(con.execute("SELECT id, project_id FROM files").fetchone()) == dict(before)
    assert photos.list_photos("dir:neu") == ["0123456789ab.jpg"] and not folder.exists()
    # a new file in the folder joins the same project; the prints stay where they are later on
    sample(lib / "Neu" / "Deckel.gcode.3mf", _plates(90))
    store.scan(wait=True)
    print_history.link_pending()
    assert _projects() == {"Neu": ("wichtig", "deko", "gedruckt", 1, ["Neu/Deckel.gcode.3mf", "Neu/Vase.gcode.3mf"])}


def test_renamed_file_keeps_project_name_and_print(lib, sample):
    _printed_project(lib, sample, "Vase.gcode.3mf")
    with store.connect() as con:
        con.execute("UPDATE projects SET name = 'Omas Vase'")
    (lib / "Vase.gcode.3mf").rename(lib / "Blumenvase.gcode.3mf")
    store.scan(wait=True)
    assert _projects() == {"Omas Vase": ("wichtig", "deko", "gedruckt", 1, ["Blumenvase.gcode.3mf"])}
    with store.connect() as con:  # the name no longer matches the print: do not guess another file for it
        assert con.execute("SELECT manual FROM print_jobs").fetchone()[0] == 1


def test_file_moved_into_another_project(lib, sample):
    _printed_project(lib, sample)
    (lib / "Deko").mkdir()
    sample(lib / "Deko" / "Schale.gcode.3mf", _plates(90))
    store.scan(wait=True)
    with store.connect() as con:
        con.execute("UPDATE projects SET notes = 'Regal', tags = 'wohnzimmer, deko' WHERE name = 'Deko'")
    (lib / "Alt" / "Vase.gcode.3mf").rename(lib / "Deko" / "Vase.gcode.3mf")
    store.scan(wait=True)
    assert _projects() == {"Deko": ("Regal\n\nwichtig", "wohnzimmer, deko", "gedruckt", 1,
                                    ["Deko/Schale.gcode.3mf", "Deko/Vase.gcode.3mf"])}


def test_only_some_files_moved(lib, sample):
    _printed_project(lib, sample)
    sample(lib / "Alt" / "Deckel.gcode.3mf", _plates(90))
    store.scan(wait=True)
    (lib / "Neu").mkdir()
    (lib / "Alt" / "Deckel.gcode.3mf").rename(lib / "Neu" / "Deckel.gcode.3mf")
    store.scan(wait=True)
    assert _projects() == {"Alt": ("wichtig", "deko", "gedruckt", 1, ["Alt/Vase.gcode.3mf"]),
                           "Neu": ("", "", "", 0, ["Neu/Deckel.gcode.3mf"])}


def test_folder_copied_first_and_deleted_later(lib, sample):
    """Moving to another drive: a scan in between already sees the copy."""
    _printed_project(lib, sample)
    with store.connect() as con:
        con.execute("UPDATE projects SET name = 'Omas Vase'")
    shutil.copytree(lib / "Alt", lib / "Neu")
    store.scan(wait=True)
    assert set(_projects()) == {"Omas Vase", "Neu"}
    shutil.rmtree(lib / "Alt")
    store.scan(wait=True)
    assert _projects() == {"Omas Vase": ("wichtig", "deko", "gedruckt", 1, ["Neu/Vase.gcode.3mf"])}


def test_file_assigned_by_hand_stays_in_its_project_after_renaming(lib, sample):
    _printed_project(lib, sample)
    sample(lib / "Deckel.gcode.3mf", _plates(90))
    store.scan(wait=True)
    with store.connect() as con:
        target = con.execute("SELECT id FROM projects WHERE name = 'Alt'").fetchone()[0]
        con.execute("UPDATE files SET project_id = ?, pinned = 1 WHERE path = 'Deckel.gcode.3mf'", (target,))
    (lib / "Deckel.gcode.3mf").rename(lib / "Kappe.gcode.3mf")
    store.scan(wait=True)
    assert _projects()["Alt"][4] == ["Alt/Vase.gcode.3mf", "Kappe.gcode.3mf"]


def test_duplicate_of_an_existing_file_is_a_file_of_its_own(lib, sample):
    _printed_project(lib, sample)
    (lib / "Neu").mkdir()
    shutil.copy(lib / "Alt" / "Vase.gcode.3mf", lib / "Neu" / "Kopie.gcode.3mf")
    store.scan(wait=True)
    assert set(_projects()) == {"Alt", "Neu"} and _projects()["Alt"][3] == 1


def test_moving_the_last_file_takes_the_notes_along(lib, sample):
    from fastapi.testclient import TestClient
    from app import main
    before = _printed_project(lib, sample)
    sample(lib / "Schale.gcode.3mf", _plates(90))
    sample(lib / "Teller.gcode.3mf", _plates(120))
    store.scan(wait=True)
    with store.connect() as con:
        ids = {r["name"]: r["id"] for r in con.execute("SELECT id, name FROM projects")}
        plain = con.execute("SELECT id FROM files WHERE path = 'Teller.gcode.3mf'").fetchone()[0]
    client = TestClient(main.app)
    page = client.post(f"/f/{before['id']}/move", data={"target": ids["Schale"], "new_name": ""}).text
    assert "Notizen, Tags, Status und Fotos sind hierher übernommen" in page
    assert _projects()["Schale"][:4] == ("wichtig", "deko", "gedruckt", 1)
    # nothing to take over: no notice
    r = client.post(f"/f/{plain}/move", data={"target": ids["Schale"], "new_name": ""}, follow_redirects=False)
    assert r.headers["location"] == f"/p/{ids['Schale']}"
    store.scan(wait=True)
    assert set(_projects()) == {"Schale"}
