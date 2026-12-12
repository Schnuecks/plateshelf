# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Schnuecks
import ftplib
import hashlib
import json
import os
import shutil
import socket
import ssl
import struct
import subprocess
import threading
import time
import zipfile

import pytest

from app import bambu_local as bl
from app import captures, store
from app import printer_import as pi

PRINTER = {"name": "X2D", "id": "SER_X2D", "code": "12345678", "ip": "127.0.0.1", "kind": "bambu"}


def test_split_json_binary_preserves_binary_bytes():
    meta = {"cmdtype": 4, "sequence": 2, "result": 1, "reply": {"note": 'a "quoted" {brace}'}}
    raw_json = json.dumps(meta, separators=(",", ":")).encode("utf-8")
    # Binary payload starts with a newline and invalid UTF-8 bytes
    binary = b"\n\x00\xff\xfePK\x03\x04{not json}"

    obj, data = bl.split_json_binary(raw_json + b"\n\n" + binary)
    assert obj == meta and data == binary

    obj2, data2 = bl.split_json_binary(raw_json + b"\r\n\r\n" + binary)
    assert obj2 == meta and data2 == binary

    obj3, data3 = bl.split_json_binary(raw_json)
    assert obj3 == meta and data3 == b""

    assert bl.split_json_binary(b"\xff\xfe") == (None, b"\xff\xfe")


def test_parse_entry_date_and_factory_filter():
    ts = time.mktime((2025, 11, 29, 14, 30, 0, 0, 0, -1))
    assert bl.parse_entry_date({"time": int(ts)}) == "Nov 29 2025"
    assert bl.parse_entry_date({"time": int(ts * 1000)}) == "Nov 29 2025"
    assert bl.parse_entry_date({"date": "2025-11-29 14:30:00"}) == "Nov 29 2025"
    assert bl.parse_entry_date({}) == ""

    assert bl.is_factory_model_path("/userdata/model/bbl/X2D/Benchy.gcode.3mf")
    assert not bl.is_factory_model_path("/userdata/model/history/Benchy.3mf")

    entries = bl._eligible_entries({"reply": {"file_lists": [
        {"name": "DisplayOnly", "path": "/userdata/model/history/DisplayOnly.3mf", "size": 42},
        {"name": "Benchy.gcode.3mf", "path": "/userdata/model/bbl/X2D/Benchy.gcode.3mf", "size": 99},
    ]}})
    assert entries == [{"name": "DisplayOnly.3mf", "path": "/userdata/model/history/DisplayOnly.3mf", "size": 42, "date": ""}]


def _recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError
        buf.extend(chunk)
    return bytes(buf)


@pytest.fixture
def bambu6000(tmp_path):
    """Real implicit-TLS mock server implementing Bambu port 6000 framing."""
    if shutil.which("openssl") is None:
        pytest.skip("openssl nicht installiert")

    key, crt = tmp_path / "k.pem", tmp_path / "c.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
         "-out", str(crt), "-days", "1", "-subj", "/CN=SER_X2D"],
        check=True, capture_output=True,
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=str(crt), keyfile=str(key))

    st = {
        "code": "12345678",
        "ability": {"allow_internal_model_download": True, "api_version": 3, "storage": ["emmc", "udisk"]},
        "listings": {},       # storage -> list[dict] or int error result
        "files": {},          # full path -> bytes
        "chunk_size": 1024,
        "inject_notify": False,
        "bad_md5": False,
        "bad_total": None,
        "reject_login_magic": None,
        "ctrl_reply_magics": None,
        "requests": [],
    }

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    srv.settimeout(0.2)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def send_frame(conn, magic, seq, payload):
        conn.sendall(bl.pack_frame(magic, seq, payload))

    magic_idx = 0

    def next_ctrl_reply_magic():
        nonlocal magic_idx
        magics = st["ctrl_reply_magics"]
        if not magics:
            return bl.MAGIC_CTRL_REPLY
        magic = magics[magic_idx % len(magics)]
        magic_idx += 1
        return magic

    def send_json(conn, seq, obj, binary=b""):
        body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        if binary:
            body += b"\n\n" + binary
        send_frame(conn, next_ctrl_reply_magic(), seq, body)

    def handle(raw):
        frame_seq = 1
        try:
            with ctx.wrap_socket(raw, server_side=True) as conn:
                conn.settimeout(5.0)
                while not stop.is_set():
                    hdr = _recv_exact(conn, 16)
                    plen, magic, _cseq, _res = struct.unpack("<IIII", hdr)
                    body = _recv_exact(conn, plen)
                    if magic == bl.MAGIC_LOGIN:
                        if st["reject_login_magic"] is not None:
                            send_frame(conn, st["reject_login_magic"], frame_seq, b"\xff\xff\xff\xff\x00\x00\x00\x00")
                            return
                        expected = bl.login_payload(st["code"])
                        if body != expected:
                            return
                        send_frame(conn, bl.MAGIC_LOGIN_REPLY, frame_seq, b"\x00\x00\x00\x00")
                        frame_seq += 1
                        continue
                    if magic != bl.MAGIC_CTRL:
                        return
                    obj = json.loads(body.decode("utf-8"))
                    mtype = obj.get("mtype")
                    seq = obj.get("sequence", 0)
                    if mtype == bl.MTYPE_SETUP:
                        send_json(conn, frame_seq, {"mtype": bl.MTYPE_SETUP, "sequence": seq, "result": 0, "reply": {}})
                        frame_seq += 1
                        continue
                    cmd = obj.get("cmdtype")
                    req = obj.get("req") or {}
                    st["requests"].append((cmd, req))
                    if cmd == bl.CMD_MEDIA_ABILITY:
                        send_json(conn, frame_seq, {
                            "mtype": bl.MTYPE_CTRL, "cmdtype": cmd, "sequence": seq,
                            "result": 0, "reply": dict(st["ability"]),
                        })
                        frame_seq += 1
                    elif cmd == bl.CMD_LIST_INFO:
                        storage = req.get("storage", "")
                        listing = st["listings"].get(storage, [])
                        if isinstance(listing, int):
                            send_json(conn, frame_seq, {
                                "mtype": bl.MTYPE_CTRL, "cmdtype": cmd, "sequence": seq, "result": listing,
                            })
                        else:
                            send_json(conn, frame_seq, {
                                "mtype": bl.MTYPE_CTRL, "cmdtype": cmd, "sequence": seq,
                                "result": 0, "reply": {"file_lists": listing},
                            })
                        frame_seq += 1
                    elif cmd == bl.CMD_FILE_DOWNLOAD:
                        path = req.get("path") or req.get("file") or ""
                        if path not in st["files"]:
                            send_json(conn, frame_seq, {
                                "mtype": bl.MTYPE_CTRL, "cmdtype": cmd, "sequence": seq, "result": 14,
                            })
                            frame_seq += 1
                            continue
                        content = st["files"][path]
                        digest = "0" * 32 if st["bad_md5"] else hashlib.md5(content).hexdigest()
                        total = len(content) if st["bad_total"] is None else st["bad_total"]
                        step = st["chunk_size"]
                        pos = 0
                        frag = 0
                        while True:
                            chunk = content[pos:pos + step]
                            last = (pos + step) >= len(content)
                            if st["inject_notify"] and frag == 0:
                                send_json(conn, frame_seq, {
                                    "mtype": bl.MTYPE_CTRL, "cmdtype": 0x0100, "sequence": 999, "result": 0,
                                })
                                frame_seq += 1
                            reply_obj = {"frag_id": frag, "offset": pos, "size": len(chunk), "total": total}
                            if last:
                                reply_obj["file_md5"] = digest
                            send_json(conn, frame_seq, {
                                "mtype": bl.MTYPE_CTRL, "cmdtype": cmd, "sequence": seq,
                                "result": 0 if last else 1, "reply": reply_obj,
                            }, binary=chunk)
                            frame_seq += 1
                            if last:
                                break
                            pos += step
                            frag += 1
        except (EOFError, OSError, ValueError):
            pass

    def serve():
        while not stop.is_set():
            try:
                raw, _addr = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=handle, args=(raw,), daemon=True).start()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield {"port": port, "state": st}
    stop.set()
    srv.close()
    thread.join(timeout=2.0)


class _EmptyFtp:
    def __call__(self, printer):
        return self

    def retrlines(self, cmd, cb):
        if cmd == "LIST /cache":
            raise ftplib.error_perm("550 No such directory")

    def retrbinary(self, cmd, cb, blocksize=8192):
        raise ftplib.error_perm("550 No such file")

    def quit(self):
        pass


def _make_unsliced(sample, tmp_path, name):
    sliced = tmp_path / f"_src_{name}"
    sample(sliced, [{"idx": 1, "sec": 60, "layers": 2, "fil": [(1, "#FFFFFFFF", 1.0)]}])
    unsliced = tmp_path / name
    with zipfile.ZipFile(sliced) as zin, zipfile.ZipFile(unsliced, "w") as zout:
        for member in zin.namelist():
            if not member.endswith(".gcode") and "slice_info" not in member:
                zout.writestr(member, zin.read(member))
    return unsliced


def test_bambu_local_full_sync_skips_bbl_and_links_history(lib, sample, tmp_path, bambu6000):
    from make_sample import png

    vase = tmp_path / "Vase.3mf"
    sample(vase, [{"idx": 1, "sec": 60, "layers": 2, "fil": [(1, "#FFFFFFFF", 1.0)]}])

    multi = tmp_path / "Multi.3mf"
    sample(multi, [{"idx": 2, "sec": 60, "layers": 2, "fil": [(1, "#0000FFFF", 1.0)]}])
    with zipfile.ZipFile(multi, "a") as z:
        z.writestr("Metadata/plate_1.png", png((1, 1, 1, 255)))

    unsliced = _make_unsliced(sample, tmp_path, "Raw.3mf")
    factory = tmp_path / "Benchy.gcode.3mf"
    sample(factory, [{"idx": 1, "sec": 60, "layers": 2, "fil": [(1, "#FFFFFFFF", 1.0)]}])

    ts = int(time.mktime((2026, 4, 3, 18, 18, 0, 0, 0, -1)))
    bambu6000["state"]["files"] = {
        "/userdata/model/history/Vase.3mf": vase.read_bytes(),
        "/userdata/model/history/Multi.3mf": multi.read_bytes(),
        "/userdata/model/history/Raw.3mf": unsliced.read_bytes(),
        "/userdata/model/bbl/X2D/Benchy.gcode.3mf": factory.read_bytes(),
    }
    bambu6000["state"]["listings"]["internal"] = [
        {"name": "Vase.3mf", "path": "/userdata/model/history/Vase.3mf", "size": vase.stat().st_size, "time": ts},
        {"name": "Multi.3mf", "path": "/userdata/model/history/Multi.3mf", "size": multi.stat().st_size, "time": ts},
        {"name": "Raw.3mf", "path": "/userdata/model/history/Raw.3mf", "size": unsliced.stat().st_size, "time": ts},
        {"name": "Benchy.gcode.3mf", "path": "/userdata/model/bbl/X2D/Benchy.gcode.3mf",
         "size": factory.stat().st_size, "time": ts},
        {"name": "notes.txt", "path": "/userdata/model/history/notes.txt", "size": 10, "time": ts},
    ]

    def connect(p):
        return pi.BambuSource(
            p,
            ftp_connect=_EmptyFtp(),
            local_connect=lambda pr: bl.BambuLocalClient(pr["ip"], pr["code"], port=bambu6000["port"]).connect(),
        )

    captures.clear()
    pi.init()
    res = pi.sync_printer(PRINTER, connect=connect)
    assert res["ok"] and res["new"] == 3 and res["files"] == 3, res

    target = lib / "From printer" / "X2D"
    assert sorted(os.listdir(target)) == ["Multi_plate_2.gcode.3mf", "Raw.3mf", "Vase.gcode.3mf"]
    assert "Benchy.gcode.3mf" not in os.listdir(target)
    assert captures.answers(PRINTER["id"])["port 6000 ability"]["data"]["allow_internal_model_download"] is True

    # Second sync does not re-download unchanged files
    res2 = pi.sync_printer(PRINTER, connect=connect)
    assert res2["ok"] and res2["new"] == 0 and res2["updated"] == 0

    # Print history links both bare filename and plate-based Bambu MQTT reports
    store.scan(wait=True)
    from app import print_history as ph
    with store.connect() as con:
        assert ph._resolve(con, PRINTER["id"], "Vase.3mf") == "From printer/X2D/Vase.gcode.3mf"
        assert ph._resolve(con, PRINTER["id"], "Multi", plate=2, printer_name="X2D") == (
            "From printer/X2D/Multi_plate_2.gcode.3mf"
        )


def test_bambu_local_falls_back_from_internal_to_emmc(lib, sample, tmp_path, bambu6000):
    part = tmp_path / "Bracket.3mf"
    sample(part, [{"idx": 1, "sec": 60, "layers": 2, "fil": [(1, "#FFFFFFFF", 1.0)]}])
    bambu6000["state"]["files"]["/userdata/model/history/Bracket.3mf"] = part.read_bytes()
    bambu6000["state"]["listings"]["internal"] = 17  # STORAGE_UNAVAILABLE
    bambu6000["state"]["listings"]["emmc"] = [
        {"name": "Bracket.3mf", "path": "/userdata/model/history/Bracket.3mf", "size": part.stat().st_size, "time": 0},
    ]

    def connect(p):
        return pi.BambuSource(
            p,
            ftp_connect=_EmptyFtp(),
            local_connect=lambda pr: bl.BambuLocalClient(pr["ip"], pr["code"], port=bambu6000["port"]).connect(),
        )

    pi.init()
    res = pi.sync_printer(PRINTER, connect=connect)
    assert res["ok"] and res["new"] == 1, res
    assert os.listdir(lib / "From printer" / "X2D") == ["Bracket.gcode.3mf"]
    list_storages = [req.get("storage") for cmd, req in bambu6000["state"]["requests"] if cmd == bl.CMD_LIST_INFO]
    assert list_storages == ["internal", "emmc"]


@pytest.mark.parametrize("ability", [
    {"api_version": 3, "storage": ["emmc", "udisk"]},
    {"allow_internal_model_download": False, "api_version": 3, "storage": ["emmc", "udisk"]},
])
def test_bambu_local_skipped_when_ability_disallowed(lib, sample, tmp_path, bambu6000, ability):
    from test_printer_import import FakePrinter

    sd = tmp_path / "FromSD.gcode.3mf"
    sample(sd, [{"idx": 1, "sec": 60, "layers": 2, "fil": [(1, "#FFFFFFFF", 1.0)]}])
    bambu6000["state"]["ability"] = ability
    bambu6000["state"]["listings"]["internal"] = [
        {"name": "Secret.3mf", "path": "/userdata/model/history/Secret.3mf", "size": sd.stat().st_size},
    ]

    def connect(p):
        return pi.BambuSource(
            p,
            ftp_connect=FakePrinter({"FromSD.gcode.3mf": (sd, "Jan 18  2026")}),
            local_connect=lambda pr: bl.BambuLocalClient(pr["ip"], pr["code"], port=bambu6000["port"]).connect(),
        )

    pi.init()
    res = pi.sync_printer(PRINTER, connect=connect)
    assert res["ok"] and res["new"] == 1 and res["files"] == 1, res
    assert os.listdir(lib / "From printer" / "X2D") == ["FromSD.gcode.3mf"]
    # LIST_INFO must not be called when allow_internal_model_download is not True
    assert not any(cmd == bl.CMD_LIST_INFO for cmd, _ in bambu6000["state"]["requests"])


def test_bambu_source_ignores_port_6000_reject_when_ftps_works(lib, sample, tmp_path, bambu6000):
    """Older printers (A1/P1) reject non-MJPEG logins on port 6000; FTPS sync must stay unaffected."""
    from test_printer_import import FakePrinter

    sd = tmp_path / "Clip.gcode.3mf"
    sample(sd, [{"idx": 1, "sec": 60, "layers": 2, "fil": [(1, "#FFFFFFFF", 1.0)]}])
    bambu6000["state"]["reject_login_magic"] = 0x0003013F

    def connect(p):
        return pi.BambuSource(
            p,
            ftp_connect=FakePrinter({"Clip.gcode.3mf": (sd, "Jan 18  2026")}),
            local_connect=lambda pr: bl.BambuLocalClient(pr["ip"], pr["code"], port=bambu6000["port"]).connect(),
        )

    pi.init()
    res = pi.sync_printer(PRINTER, connect=connect)
    assert res["ok"] and res["new"] == 1 and res["error"] is None, res


def test_bambu_source_combines_ftps_and_internal_and_dedupes(lib, sample, tmp_path, bambu6000):
    from test_printer_import import FakePrinter

    shared = tmp_path / "Shared.gcode.3mf"
    sample(shared, [{"idx": 1, "sec": 60, "layers": 2, "fil": [(1, "#FFFFFFFF", 1.0)]}])
    internal_only = tmp_path / "InternalOnly.3mf"
    sample(internal_only, [{"idx": 1, "sec": 90, "layers": 3, "fil": [(1, "#FF0000FF", 2.0)]}])

    pi.init()
    # First sync imports from FTPS, then library scans its SHA-256
    assert pi.sync_printer(
        PRINTER,
        connect=lambda p: pi.BambuSource(
            p,
            ftp_connect=FakePrinter({"Shared.gcode.3mf": (shared, "Jan 18  2026")}),
            local_connect=lambda _pr: (_ for _ in ()).throw(ConnectionRefusedError("closed")),
        ),
    )["new"] == 1
    store.scan(wait=True)

    bambu6000["state"]["files"] = {
        "/userdata/model/history/SharedCopy.3mf": shared.read_bytes(),
        "/userdata/model/history/InternalOnly.3mf": internal_only.read_bytes(),
    }
    bambu6000["state"]["listings"]["internal"] = [
        {"name": "SharedCopy.3mf", "path": "/userdata/model/history/SharedCopy.3mf", "size": shared.stat().st_size},
        {"name": "InternalOnly.3mf", "path": "/userdata/model/history/InternalOnly.3mf",
         "size": internal_only.stat().st_size},
    ]

    res = pi.sync_printer(
        PRINTER,
        connect=lambda p: pi.BambuSource(
            p,
            ftp_connect=FakePrinter({"Shared.gcode.3mf": (shared, "Jan 18  2026")}),
            local_connect=lambda pr: bl.BambuLocalClient(pr["ip"], pr["code"], port=bambu6000["port"]).connect(),
        ),
    )
    assert res["ok"] and res["new"] == 1, res  # SharedCopy is linked, only InternalOnly is new
    assert sorted(os.listdir(lib / "From printer" / "X2D")) == ["InternalOnly.gcode.3mf", "Shared.gcode.3mf"]


def test_bambu_source_works_when_ftps_refused_but_port_6000_available(lib, sample, tmp_path, bambu6000):
    part = tmp_path / "OnlyInternal.3mf"
    sample(part, [{"idx": 1, "sec": 60, "layers": 2, "fil": [(1, "#FFFFFFFF", 1.0)]}])
    bambu6000["state"]["files"]["/userdata/model/history/OnlyInternal.3mf"] = part.read_bytes()
    bambu6000["state"]["listings"]["internal"] = [
        {"name": "OnlyInternal.3mf", "path": "/userdata/model/history/OnlyInternal.3mf", "size": part.stat().st_size},
    ]

    def refused(_p):
        raise ConnectionRefusedError("FTPS disabled")

    pi.init()
    res = pi.sync_printer(
        PRINTER,
        connect=lambda p: pi.BambuSource(
            p,
            ftp_connect=refused,
            local_connect=lambda pr: bl.BambuLocalClient(pr["ip"], pr["code"], port=bambu6000["port"]).connect(),
        ),
    )
    assert res["ok"] and res["new"] == 1, res
    assert os.listdir(lib / "From printer" / "X2D") == ["OnlyInternal.gcode.3mf"]


def test_bambu_source_preserves_ftps_auth_and_timeout_errors(lib):
    local_called = []

    def bad_auth(_p):
        raise ftplib.error_perm("530 Login incorrect")

    def timed_out(_p):
        raise TimeoutError("timed out")

    pi.init()
    res_auth = pi.sync_printer(
        PRINTER,
        connect=lambda p: pi.BambuSource(p, ftp_connect=bad_auth, local_connect=lambda _pr: local_called.append(1)),
    )
    assert res_auth["auth_failed"] and "Zugangscode" in res_auth["error"]
    assert local_called == []

    res_timeout = pi.sync_printer(
        PRINTER,
        connect=lambda p: pi.BambuSource(p, ftp_connect=timed_out, local_connect=lambda _pr: local_called.append(1)),
    )
    assert not res_timeout["ok"] and "nicht erreichbar" in res_timeout["error"]
    assert local_called == []


def test_bambu_local_download_skips_notify_and_checks_integrity(lib, sample, tmp_path, bambu6000):
    part = tmp_path / "Chunked.3mf"
    sample(part, [{"idx": 1, "sec": 60, "layers": 2, "fil": [(1, "#FFFFFFFF", 1.0)]}])
    raw = part.read_bytes()
    assert len(raw) > 1024  # ensures multi-frame streaming
    bambu6000["state"]["files"]["/userdata/model/history/Chunked.3mf"] = raw
    bambu6000["state"]["listings"]["internal"] = [
        {"name": "Chunked.3mf", "path": "/userdata/model/history/Chunked.3mf", "size": len(raw)},
    ]
    bambu6000["state"]["chunk_size"] = 512
    bambu6000["state"]["inject_notify"] = True

    def connect(p):
        return pi.BambuSource(
            p,
            ftp_connect=_EmptyFtp(),
            local_connect=lambda pr: bl.BambuLocalClient(pr["ip"], pr["code"], port=bambu6000["port"]).connect(),
        )

    # Corrupted MD5: rejected and temporary .part file cleaned up
    bambu6000["state"]["bad_md5"] = True
    pi.init()
    res_bad = pi.sync_printer(PRINTER, connect=connect)
    assert res_bad["ok"] and res_bad["new"] == 0
    target = lib / "From printer" / "X2D"
    assert not target.exists() or os.listdir(target) == []

    # Truncated total check: rejected
    bambu6000["state"]["bad_md5"] = False
    bambu6000["state"]["bad_total"] = len(raw) + 100
    res_trunc = pi.sync_printer(PRINTER, connect=connect)
    assert res_trunc["ok"] and res_trunc["new"] == 0
    assert not target.exists() or os.listdir(target) == []

    # Valid multi-chunk transfer with unsolicited notify frame mid-stream
    bambu6000["state"]["bad_total"] = None
    res_ok = pi.sync_printer(PRINTER, connect=connect)
    assert res_ok["ok"] and res_ok["new"] == 1
    assert (target / "Chunked.gcode.3mf").read_bytes() == raw


def test_bambu_local_accepts_variable_ctrl_reply_high_byte(lib, sample, tmp_path, bambu6000):
    """X2D varies the high byte of CTRL reply markers (e.g. 0xb102013f, 0xa302013f, 0xae02013f)."""
    for magic in (0x0002013F, 0xB102013F, 0xA302013F, 0xAE02013F):
        assert bl.is_ctrl_reply_magic(magic)
    for magic in (0x0001013F, 0x0003013F, 0xAE03013F, 0):
        assert not bl.is_ctrl_reply_magic(magic)

    part = tmp_path / "HighByte.3mf"
    sample(part, [{"idx": 1, "sec": 60, "layers": 2, "fil": [(1, "#FFFFFFFF", 1.0)]}])
    raw = part.read_bytes()
    assert len(raw) > 512

    bambu6000["state"]["ctrl_reply_magics"] = [0xB102013F, 0xA302013F, 0xAE02013F]
    bambu6000["state"]["chunk_size"] = 512
    bambu6000["state"]["files"]["/userdata/model/history/HighByte.3mf"] = raw
    bambu6000["state"]["listings"]["internal"] = [
        {"name": "HighByte.3mf", "path": "/userdata/model/history/HighByte.3mf", "size": len(raw)},
    ]

    def connect(p):
        return pi.BambuSource(
            p,
            ftp_connect=_EmptyFtp(),
            local_connect=lambda pr: bl.BambuLocalClient(pr["ip"], pr["code"], port=bambu6000["port"]).connect(),
        )

    pi.init()
    res = pi.sync_printer(PRINTER, connect=connect)
    assert res["ok"] and res["new"] == 1 and res["files"] == 1, res
    assert (lib / "From printer" / "X2D" / "HighByte.gcode.3mf").read_bytes() == raw
