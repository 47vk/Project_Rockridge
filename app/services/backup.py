"""The full backup the owner downloads from Settings.

One zip, protected with the backup password, holding everything needed to rebuild the
system or simply to read the figures without it:

    ridge.db            the whole database, copied while the app keeps running
    uploads/            files added to the app (the quote logo)
    spreadsheets/       expenses, work days, payments, projects and the entries made by
                        hand under Banking, as CSV for Excel
    READ ME.txt         what the above are and how to put them back

The zip uses WinZip's AES-256 format (AE-2), which 7-Zip, WinZip, Keka and The Unarchiver
open. Python's own zipfile module cannot write an encrypted zip, so the container is
written here; AES itself comes from the `cryptography` package.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import struct
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO, Iterable, Iterator
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from sqlalchemy.orm import Session

from ..db import get_setting
from ..util import utcnow
from . import exports

MIN_BACKUP_PASSWORD = 12
PASSWORD_KEY = "backup_password"
LAST_DOWNLOAD_KEY = "backup_last_download"
STATUS_FILE = "backup-status.json"  # written into the data folder by the nightly backup job
REMIND_AFTER_DAYS = 30
NIGHTLY_LATE_AFTER_HOURS = 36
CHUNK = 64 * 1024


# ---------- an AES-256 encrypted zip ----------

class _WinZipCounterMode:
    """AES in counter mode as WinZip defines it: the counter is a 16-byte little-endian
    number that starts at 1. (The usual counter mode counts big-endian, so it cannot be used.)"""

    def __init__(self, key: bytes) -> None:
        self._block = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        self._counter = 1
        self._spare = b""

    def crypt(self, data: bytes) -> bytes:
        missing = len(data) - len(self._spare)
        if missing > 0:
            blocks = -(-missing // 16)
            counters = b"".join(
                n.to_bytes(16, "little") for n in range(self._counter, self._counter + blocks)
            )
            self._counter += blocks
            self._spare += self._block.update(counters)
        stream, self._spare = self._spare[: len(data)], self._spare[len(data):]
        mixed = int.from_bytes(data, "little") ^ int.from_bytes(stream, "little")
        return mixed.to_bytes(len(data), "little")


def derive_keys(password: bytes, salt: bytes) -> tuple[bytes, bytes, bytes]:
    """The encryption key, the signing key and the 2-byte password check for one entry."""
    material = hashlib.pbkdf2_hmac("sha1", password, salt, 1000, 66)
    return material[:32], material[32:64], material[64:]


class AesZipWriter:
    """Writes a zip in which every entry is compressed, then encrypted with AES-256.

    `out` must be a file opened for binary writing that can seek: each entry's sizes are
    filled in after its data has been written. Entries of 4 GB or more are refused, as
    that needs the zip64 extension, which this does not write.
    """

    _VERSION = 51  # the zip version that introduced AES entries
    _FLAGS = 0x0001 | 0x0800  # encrypted; names are UTF-8
    _METHOD_AES = 99
    _LIMIT = 0xFFFFFFFF

    def __init__(self, out: BinaryIO, password: str) -> None:
        if not password:
            raise ValueError("An encrypted zip needs a password.")
        self._out = out
        self._password = password.encode("utf-8")
        self._entries: list[tuple[bytes, int, int, int, int, int]] = []
        self._closed = False

    # Extra field 0x9901: AE-2, vendor "AE", strength 3 (256-bit), really compressed with deflate.
    _AES_EXTRA = struct.pack("<HHH2sBH", 0x9901, 7, 2, b"AE", 3, zlib.DEFLATED)

    def add(self, name: str, chunks: Iterable[bytes], modified: datetime) -> None:
        """Add one entry. `chunks` yields its content piece by piece."""
        raw_name = name.replace("\\", "/").encode("utf-8")
        dos_date = ((max(modified.year, 1980) - 1980) << 9) | (modified.month << 5) | modified.day
        dos_time = (modified.hour << 11) | (modified.minute << 5) | (modified.second // 2)

        salt = os.urandom(16)
        key, sign_key, check = derive_keys(self._password, salt)
        cipher = _WinZipCounterMode(key)
        signature = hmac.new(sign_key, digestmod=hashlib.sha1)
        squeeze = zlib.compressobj(6, zlib.DEFLATED, -15)

        header_at = self._out.tell()
        self._out.write(
            struct.pack("<LHHHHHLLLHH", 0x04034B50, self._VERSION, self._FLAGS, self._METHOD_AES,
                        dos_time, dos_date, 0, 0, 0, len(raw_name), len(self._AES_EXTRA))
        )
        self._out.write(raw_name + self._AES_EXTRA)
        self._out.write(salt + check)
        plain_size = 0
        packed_size = len(salt) + len(check)

        def put(squeezed: bytes) -> int:
            if not squeezed:
                return 0
            secret = cipher.crypt(squeezed)
            signature.update(secret)
            self._out.write(secret)
            return len(secret)

        for chunk in chunks:
            plain_size += len(chunk)
            packed_size += put(squeeze.compress(chunk))
        packed_size += put(squeeze.flush())
        self._out.write(signature.digest()[:10])
        packed_size += 10
        if plain_size >= self._LIMIT or packed_size >= self._LIMIT:
            raise ValueError(f"{name} is too large for this backup format (4 GB or more).")

        end = self._out.tell()
        self._out.seek(header_at + 18)  # the two size fields of the header written above
        self._out.write(struct.pack("<LL", packed_size, plain_size))
        self._out.seek(end)
        self._entries.append((raw_name, dos_time, dos_date, packed_size, plain_size, header_at))

    def add_bytes(self, name: str, data: bytes, modified: datetime) -> None:
        self.add(name, [data], modified)

    def add_file(self, name: str, path: Path, modified: datetime | None = None) -> None:
        when = modified or datetime.fromtimestamp(path.stat().st_mtime)
        self.add(name, _read_in_chunks(path), when)

    def close(self) -> None:
        """Write the list of entries that ends every zip. Nothing can be added afterwards."""
        if self._closed:
            return
        self._closed = True
        start = self._out.tell()
        if len(self._entries) >= 0xFFFF or start >= self._LIMIT:
            raise ValueError("The backup is too large for this format.")
        for raw_name, dos_time, dos_date, packed_size, plain_size, header_at in self._entries:
            self._out.write(
                struct.pack("<LHHHHHHLLLHHHHHLL", 0x02014B50, self._VERSION, self._VERSION, self._FLAGS,
                            self._METHOD_AES, dos_time, dos_date, 0, packed_size, plain_size,
                            len(raw_name), len(self._AES_EXTRA), 0, 0, 0, 0, header_at)
            )
            self._out.write(raw_name + self._AES_EXTRA)
        size = self._out.tell() - start
        count = len(self._entries)
        self._out.write(struct.pack("<LHHHHLLH", 0x06054B50, 0, 0, count, count, size, start, 0))


def _read_in_chunks(path: Path) -> Iterator[bytes]:
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(CHUNK)
            if not chunk:
                return
            yield chunk


# ---------- what goes in the backup ----------

def snapshot_database(source: Path, target: Path) -> None:
    """A complete, consistent copy of the database, taken while the app keeps running.

    The copy is checked before it is trusted, and left as one plain file (no -wal or -shm
    beside it), so it opens anywhere, including from a read-only pendrive.
    """
    src = sqlite3.connect(source)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")
        verdict = dst.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        src.close()
        dst.close()
    if verdict != "ok":
        raise RuntimeError(f"The copy of the database failed its check: {verdict}")


READ_ME = """\
RIDGE FINANCE: FULL BACKUP
Made {when}

WHAT IS IN HERE

  ridge.db        Everything in the system: projects, expenses, the labour schedule,
                  payments, quotes, settings and the record of every change.
  uploads         Files added to the system, such as the quote logo.
  spreadsheets    The same figures as plain tables that open in Excel without the system:
                  expenses.csv, work-days.csv, payments.csv, projects.csv, and banking.csv
                  (the deposits, withdrawals and moves made by hand under Banking, and
                  what the credit card owed on the day Banking starts; its last column
                  says whether Banking counts each one).

KEEP THIS FILE SAFE

  Keep one copy on the laptop and one on a pendrive stored somewhere else. Anyone who
  has this file and the backup password can read all of it.

PUTTING IT BACK

  On the server, copy ridge.db there and run:

      sudo ridge restore /path/to/ridge.db

  The uploads folder goes back to /var/lib/ridge/uploads. The full steps are in DEPLOY.md,
  under "Restoring from a backup".
"""


def write_backup(out: BinaryIO, *, db: Session, db_path: Path, data_dir: Path, password: str,
                 work_dir: Path, zone: str) -> list[str]:
    """Write the full backup into `out` and return the names of what went in.

    `work_dir` is a private folder for the temporary copy of the database; the copy is
    removed again before this returns.
    """
    now = datetime.now(ZoneInfo(zone)).replace(tzinfo=None)
    archive = AesZipWriter(out, password)
    names: list[str] = []

    copy = work_dir / "ridge-snapshot.db"
    try:
        snapshot_database(db_path, copy)
        archive.add_file("ridge.db", copy, now)
        names.append("ridge.db")
    finally:
        copy.unlink(missing_ok=True)

    uploads = data_dir / "uploads"
    if uploads.is_dir():
        for path in sorted(p for p in uploads.rglob("*") if p.is_file()):
            name = "uploads/" + path.relative_to(uploads).as_posix()
            archive.add_file(name, path)
            names.append(name)

    for export in exports.NAMES:
        header, rows = exports.table(db, export)
        name = f"spreadsheets/{export}.csv"
        archive.add_bytes(name, exports.csv_text(header, rows).encode("utf-8"), now)
        names.append(name)

    archive.add_bytes("READ ME.txt", READ_ME.format(when=now.strftime("%B %d, %Y at %H:%M")).encode("utf-8"), now)
    names.append("READ ME.txt")
    archive.close()
    return names


# ---------- what Settings shows ----------

def _parse_utc(text: str | None) -> datetime | None:
    try:
        when = datetime.fromisoformat((text or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def status(db: Session, data_dir: Path) -> dict:
    """Where the backups stand: the last nightly copy, and the last download."""
    now = utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    nightly = None
    try:
        record = json.loads((data_dir / STATUS_FILE).read_text(encoding="utf-8"))
        when = _parse_utc(record.get("at"))
        if when is not None:
            nightly = {
                "at": when,
                "file": str(record.get("file", ""))[:120],
                "bytes": int(record.get("bytes") or 0),
                "late": now - when > timedelta(hours=NIGHTLY_LATE_AFTER_HOURS),
            }
    except (OSError, ValueError, TypeError, AttributeError):
        nightly = None

    downloaded = _parse_utc(get_setting(db, LAST_DOWNLOAD_KEY, ""))
    return {
        "nightly": nightly,
        "downloaded": downloaded,
        "download_due": downloaded is None or now - downloaded > timedelta(days=REMIND_AFTER_DAYS),
        "has_password": bool(get_setting(db, PASSWORD_KEY, "")),
        "min_password": MIN_BACKUP_PASSWORD,
        "remind_days": REMIND_AFTER_DAYS,
    }
