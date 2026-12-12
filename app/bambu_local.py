# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Schnuecks
"""Read-only client for Bambu Lab's local file service on TCP port 6000.

Some newer Bambu models (such as the X2D) store print jobs sent from Bambu Studio
in internal eMMC storage that the FTPS server on port 990 does not expose. Those
printers serve internal models over an implicit-TLS framing protocol on port 6000
("BambuTunnelLocal") using the same "bblp" user and LAN access code.

Support depends on model and firmware: this client checks
``allow_internal_model_download`` via REQUEST_MEDIA_ABILITY (cmdtype 7) first so
printers that disallow internal model downloads (e.g. P2S, H2C, H2D) or use port
6000 for MJPEG live view (A1, P1) are skipped without errors.

Pre-installed factory demo models under ``/userdata/model/bbl/`` are skipped so
the library only receives user print jobs (just as FTPS skips ``/model/``).
"""
from __future__ import annotations

import hashlib
import json
import secrets
import socket
import ssl
import struct
import time
from datetime import datetime

PORT = 6000

MAGIC_LOGIN = 0x0101013F
MAGIC_LOGIN_REPLY = 0x0001013F
MAGIC_CTRL = 0x0102013F
MAGIC_CTRL_REPLY = 0x0002013F
MAGIC_TYPE_MASK = 0x00FFFFFF

MTYPE_SETUP = 12291  # 0x3003
MTYPE_CTRL = 12289   # 0x3001

CMD_LIST_INFO = 1
CMD_FILE_DOWNLOAD = 4
CMD_MEDIA_ABILITY = 7

RESULT_OK = 0
RESULT_CONTINUE = 1

CLIENT_VERSION = "02.03.00.00"
CONNECT_TIMEOUT = 3.0
READ_TIMEOUT = 15.0
DOWNLOAD_TIMEOUT = 30.0
MAX_FRAME_PAYLOAD = 16 * 1024 * 1024
MAX_SKIPPED_FRAMES = 64

FACTORY_MODEL_PREFIX = "/userdata/model/bbl/"
HISTORY_MODEL_PREFIX = "/userdata/model/history/"

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_DATE_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M")


def _format_remote_date(ts: float) -> str:
    """Format a Unix timestamp like the FTPS listing ('Apr 03 18:18' or 'Nov 29 2025')."""
    t, now = time.localtime(ts), time.localtime()
    rest = f"{t.tm_hour:02d}:{t.tm_min:02d}" if t.tm_year == now.tm_year else str(t.tm_year)
    return f"{_MONTHS[t.tm_mon - 1]} {t.tm_mday:02d} {rest}"


def parse_entry_date(item: dict) -> str:
    """Best-effort date string from a LIST_INFO entry (Unix timestamp or date text)."""
    raw_time = item.get("time")
    if raw_time not in (None, "", 0, "0"):
        try:
            ts = float(raw_time)
            if ts > 1e11:  # milliseconds
                ts /= 1000.0
            if ts > 0:
                return _format_remote_date(ts)
        except (TypeError, ValueError, OSError, OverflowError):
            pass
    raw_date = str(item.get("date") or "").strip()
    if raw_date:
        for fmt in _DATE_FORMATS:
            try:
                return _format_remote_date(datetime.strptime(raw_date, fmt).timestamp())
            except ValueError:
                continue
        try:
            return _format_remote_date(datetime.fromisoformat(raw_date).timestamp())
        except ValueError:
            pass
    return ""


def is_ctrl_reply_magic(magic: int) -> bool:
    """Match CTRL reply frames regardless of the high byte (e.g. X2D's 0xae02013f)."""
    return (magic & MAGIC_TYPE_MASK) == MAGIC_CTRL_REPLY


def pack_frame(magic: int, seq: int, payload: bytes) -> bytes:
    """Build a 16-byte little-endian header followed by payload bytes."""
    return struct.pack("<IIII", len(payload), magic, seq & 0xFFFFFFFF, 0) + payload


def login_payload(access_code: str, username: str = "bblp") -> bytes:
    """16-byte login payload: username (8 B NUL-padded) + access code (8 B NUL-padded)."""
    user = username.encode("ascii", errors="replace")[:8].ljust(8, b"\x00")
    code = access_code.encode("ascii", errors="replace")[:8].ljust(8, b"\x00")
    return user + code


def _json_prefix_end(data: bytes) -> int | None:
    """End byte index of a leading JSON object, without decoding any binary tail."""
    if not data.startswith(b"{"):
        return None
    depth = 0
    in_str = False
    escaped = False
    for i, b in enumerate(data):
        if in_str:
            if escaped:
                escaped = False
            elif b == 0x5C:  # backslash
                escaped = True
            elif b == 0x22:  # double quote
                in_str = False
            continue
        if b == 0x22:
            in_str = True
        elif b == 0x7B:  # {
            depth += 1
        elif b == 0x7D:  # }
            depth -= 1
            if depth == 0:
                return i + 1
    return None


def split_json_binary(data: bytes) -> tuple[dict | None, bytes]:
    """Split a CTRL frame body into its JSON prefix and any following binary data.

    Only an explicit ``\\n\\n`` or ``\\r\\n\\r\\n`` separator is skipped so leading
    whitespace bytes in binary file chunks are preserved verbatim.
    """
    end = _json_prefix_end(data)
    if end is None:
        return None, data
    try:
        obj = json.loads(data[:end].decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, data
    if not isinstance(obj, dict):
        return None, data
    start = end
    if data[start:start + 2] == b"\n\n":
        start += 2
    elif data[start:start + 4] == b"\r\n\r\n":
        start += 4
    return obj, data[start:]


def _read_exact(sock: socket.socket, size: int) -> bytes:
    if size == 0:
        return b""
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(min(65536, size - len(buf)))
        if not chunk:
            raise OSError("Verbindung zum Drucker unerwartet geschlossen")
        buf.extend(chunk)
    return bytes(buf)


def is_factory_model_path(path: str) -> bool:
    """Pre-installed Bambu demo models live under /userdata/model/bbl/."""
    normalized = path.replace("\\", "/")
    return normalized.startswith(FACTORY_MODEL_PREFIX) or "/model/bbl/" in normalized


def _eligible_entries(reply: dict) -> list[dict]:
    """Extract downloadable .3mf/.gcode.3mf model entries from a LIST_INFO reply."""
    raw = (reply.get("reply") or {}).get("file_lists")
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").strip().replace("\\", "/")
        name = str(item.get("name") or "").strip()
        if path and is_factory_model_path(path):
            continue
        target = path or name
        if not target:
            continue
        low = (path or name).lower()
        if not (low.endswith(".gcode.3mf") or low.endswith(".3mf")):
            continue
        if path.startswith(HISTORY_MODEL_PREFIX):
            rel = path[len(HISTORY_MODEL_PREFIX):].lstrip("/")
        else:
            rel = name or path.rsplit("/", 1)[-1]
        parts = [p for p in rel.split("/") if p]
        if not parts or any(p in (".", "..") or p.startswith(".") for p in parts):
            continue
        rel = "/".join(parts)
        if rel in seen:
            continue
        seen.add(rel)
        try:
            size = max(0, int(item.get("size") or 0))
        except (TypeError, ValueError):
            size = 0
        out.append({"name": rel, "path": path or rel, "size": size, "date": parse_entry_date(item)})
    return out


class BambuLocalClient:
    """Synchronous implicit-TLS client for Bambu Lab port 6000 CTRL sessions."""

    def __init__(self, host: str, access_code: str, *, port: int = PORT,
                 connect_timeout: float = CONNECT_TIMEOUT, timeout: float = READ_TIMEOUT):
        self.host = host.strip()
        self.access_code = access_code
        self.port = port
        self.connect_timeout = connect_timeout
        self.timeout = timeout
        self._sock: ssl.SSLSocket | None = None
        self._frame_seq = secrets.randbelow(0x7FFFFFFE) + 1
        self._cmd_seq = 1
        self.pid = f"{self._frame_seq:08x}"

    def _next_frame_seq(self) -> int:
        seq = self._frame_seq
        self._frame_seq = (self._frame_seq + 1) & 0xFFFFFFFF
        return seq

    def _next_cmd_seq(self) -> int:
        seq = self._cmd_seq
        self._cmd_seq += 1
        return seq

    def _send_frame(self, magic: int, payload: bytes) -> None:
        if self._sock is None:
            raise OSError("not connected")
        frame = pack_frame(magic, self._next_frame_seq(), payload)
        self._sock.sendall(frame[:16])
        if payload:
            self._sock.sendall(frame[16:])

    def _read_frame(self, timeout: float | None = None) -> tuple[int, int, bytes]:
        if self._sock is None:
            raise OSError("not connected")
        self._sock.settimeout(self.timeout if timeout is None else timeout)
        hdr = _read_exact(self._sock, 16)
        payload_len, magic, seq, _reserved = struct.unpack("<IIII", hdr)
        if payload_len > MAX_FRAME_PAYLOAD:
            raise OSError(f"Antwort-Frame zu groß ({payload_len} Byte)")
        body = _read_exact(self._sock, payload_len)
        return magic, seq, body

    def connect(self) -> BambuLocalClient:
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # printer uses a self-signed certificate
        raw = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
        try:
            sock = ctx.wrap_socket(raw, server_hostname=self.host)
        except Exception:
            raw.close()
            raise
        self._sock = sock
        try:
            self._handshake()
        except Exception:
            self.close()
            raise
        return self

    def _handshake(self) -> None:
        self._send_frame(MAGIC_LOGIN, login_payload(self.access_code))
        magic, _seq, _body = self._read_frame(self.connect_timeout)
        if magic != MAGIC_LOGIN_REPLY:
            raise OSError(f"unerwartete Login-Antwort (0x{magic:08x})")

        setup = json.dumps({
            "sequence": 0,
            "mtype": MTYPE_SETUP,
            "req": {
                "t_av": 1,
                "mtype": MTYPE_CTRL,
                "peer_t": 3,
                "pid": self.pid,
                "ver": CLIENT_VERSION,
            },
        }, separators=(",", ":")).encode("utf-8")
        self._send_frame(MAGIC_CTRL, setup)
        for _ in range(MAX_SKIPPED_FRAMES):
            magic, _seq, body = self._read_frame(self.connect_timeout)
            if not is_ctrl_reply_magic(magic):
                continue
            obj, _binary = split_json_binary(body)
            if not obj or obj.get("mtype") != MTYPE_SETUP or obj.get("sequence", 0) != 0:
                continue
            if obj.get("result") != RESULT_OK:
                raise OSError(f"Port-6000-Setup fehlgeschlagen (result={obj.get('result')})")
            return
        raise OSError("keine Setup-Antwort auf Port 6000")

    def _send_ctrl(self, cmdtype: int, req: dict) -> int:
        seq = self._next_cmd_seq()
        body = json.dumps({
            "mtype": MTYPE_CTRL,
            "cmdtype": cmdtype,
            "sequence": seq,
            "req": req,
        }, separators=(",", ":")).encode("utf-8")
        self._send_frame(MAGIC_CTRL, body)
        return seq

    def _request(self, cmdtype: int, req: dict, *, timeout: float | None = None) -> dict:
        seq = self._send_ctrl(cmdtype, req)
        for _ in range(MAX_SKIPPED_FRAMES):
            magic, _fseq, body = self._read_frame(timeout)
            if not is_ctrl_reply_magic(magic):
                continue
            obj, _binary = split_json_binary(body)
            if obj and obj.get("cmdtype") == cmdtype and obj.get("sequence") == seq:
                return obj
        raise OSError(f"keine passende Antwort für cmdtype={cmdtype}")

    def media_ability(self) -> dict:
        """Query firmware media capabilities (cmdtype 7); returns the reply dict."""
        resp = self._request(
            CMD_MEDIA_ABILITY,
            {"api_version": 3, "peer": "studio", "peer_t": 3},
            timeout=self.connect_timeout,
        )
        if resp.get("result") != RESULT_OK:
            raise OSError(f"REQUEST_MEDIA_ABILITY fehlgeschlagen (result={resp.get('result')})")
        reply = resp.get("reply")
        return reply if isinstance(reply, dict) else {}

    def list_internal_models(self) -> list[dict]:
        """List eligible model files from internal storage ('internal', fallback 'emmc')."""
        last_error: OSError | None = None
        for storage in ("internal", "emmc"):
            try:
                resp = self._request(CMD_LIST_INFO, {
                    "type": "model",
                    "api_version": 2,
                    "notify": "DETAIL",
                    "storage": storage,
                })
            except OSError as exc:
                last_error = exc
                continue
            result = resp.get("result")
            if result not in (RESULT_OK, RESULT_CONTINUE):
                last_error = OSError(f"LIST_INFO ({storage}) fehlgeschlagen (result={result})")
                continue
            entries = _eligible_entries(resp)
            if entries:
                return entries
            last_error = None  # listing succeeded, just empty; still try fallback storage
        if last_error is not None:
            raise last_error
        return []

    def download(self, remote_path: str, fh) -> None:
        """Stream a file from the printer into fh, verifying size and MD5 when supplied."""
        req = {"path": remote_path, "offset": 0} if remote_path.startswith("/") else {"file": remote_path, "offset": 0}
        seq = self._send_ctrl(CMD_FILE_DOWNLOAD, req)
        md5 = hashlib.md5()
        written = 0
        skipped = 0
        while True:
            magic, _fseq, body = self._read_frame(DOWNLOAD_TIMEOUT)
            if not is_ctrl_reply_magic(magic):
                skipped += 1
                if skipped > MAX_SKIPPED_FRAMES:
                    raise OSError("Download abgebrochen (zu viele unerwartete Frames)")
                continue
            obj, chunk = split_json_binary(body)
            if not obj or obj.get("cmdtype") != CMD_FILE_DOWNLOAD or obj.get("sequence") != seq:
                skipped += 1
                if skipped > MAX_SKIPPED_FRAMES:
                    raise OSError("Download abgebrochen (keine passenden Daten-Frames)")
                continue
            skipped = 0
            result = obj.get("result")
            if result not in (RESULT_OK, RESULT_CONTINUE):
                raise OSError(f"Download fehlgeschlagen (result={result})")
            resp = obj.get("reply") or {}
            if chunk and not resp.get("mem_dl_param_size"):
                fh.write(chunk)
                md5.update(chunk)
                written += len(chunk)
            if result == RESULT_OK:
                expect_total = resp.get("total")
                if expect_total is not None:
                    try:
                        total_int = int(expect_total)
                    except (TypeError, ValueError):
                        total_int = 0
                    if total_int > 0 and written != total_int:
                        raise OSError(f"unvollständig ({written} von {total_int} Byte)")
                expect_md5 = str(resp.get("file_md5") or "").strip().lower()
                if expect_md5 and md5.hexdigest().lower() != expect_md5:
                    raise OSError("Prüfsumme (MD5) stimmt nicht")
                return

    def close(self) -> None:
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
