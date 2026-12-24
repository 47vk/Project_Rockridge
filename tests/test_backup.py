"""The full backup: one AES-256 zip of the database, uploaded files and spreadsheets."""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from sqlalchemy import func, select

from app.auth import device_name
from app.cli import seed_demo_data
from app.db import get_setting
from app.models import AuditLog, Expense, Project
from app.services import backup
from app.util import today

from .conftest import TEST_PASSWORD

BACKUP_PASSWORD = "pendrive-copy-2026"


class WrongPassword(Exception):
    pass


def read_aes_zip(data: bytes, password: str) -> dict[str, bytes]:
    """Open a WinZip AES-256 zip, written from the format's specification rather than
    from the app's writer, so the two check each other."""
    end = data.rindex(b"PK\x05\x06")
    count, _size, at = struct.unpack("<HLL", data[end + 10:end + 20])
    out: dict[str, bytes] = {}
    for _ in range(count):
        (sig, _made, needed, flags, method, _time, _date, crc, packed, plain,
         name_len, extra_len, comment_len, _disk, _int, _ext, local_at) = struct.unpack("<LHHHHHHLLLHHHHHLL", data[at:at + 46])
        assert sig == 0x02014B50 and needed == 51 and method == 99 and flags & 1 and flags & 0x800 and crc == 0
        name = data[at + 46:at + 46 + name_len].decode("utf-8")
        extra = data[at + 46 + name_len:at + 46 + name_len + extra_len]
        header_id, extra_size, version, vendor, strength, real_method = struct.unpack("<HHH2sBH", extra)
        assert (header_id, extra_size, version, vendor, strength, real_method) == (0x9901, 7, 2, b"AE", 3, 8)
        at += 46 + name_len + extra_len + comment_len

        local = struct.unpack("<LHHHHHLLLHH", data[local_at:local_at + 30])
        assert local[0] == 0x04034B50 and local[7:9] == (packed, plain)   # same sizes in both headers
        start = local_at + 30 + local[9] + local[10]
        blob = data[start:start + packed]
        salt, check, secret, mac = blob[:16], blob[16:18], blob[18:-10], blob[-10:]
        material = hashlib.pbkdf2_hmac("sha1", password.encode(), salt, 1000, 66)
        if material[64:] != check:
            raise WrongPassword(name)
        assert hmac.new(material[32:64], secret, hashlib.sha1).digest()[:10] == mac, f"{name} was altered"
        block = Cipher(algorithms.AES(material[:32]), modes.ECB()).encryptor()
        stream = b"".join(block.update((n + 1).to_bytes(16, "little")) for n in range(-(-len(secret) // 16)))
        squeezed = bytes(a ^ b for a, b in zip(secret, stream))
        content = zlib.decompress(squeezed, -15)
        assert len(content) == plain
        out[name] = content
    return out


def test_aes_zip_holds_what_was_put_in(tmp_path):
    big = bytes(range(256)) * 700          # spans several read chunks and many cipher blocks
    path = tmp_path / "t.zip"
    when = datetime(2026, 12, 10, 21, 45, 30)
    with path.open("w+b") as out:
        archive = backup.AesZipWriter(out, "correct horse battery")
        archive.add_bytes("empty.txt", b"", when)
        archive.add_bytes("notes/été.txt", "Reçu payé".encode("utf-8"), when)
        archive.add("big.bin", (big[i:i + 5000] for i in range(0, len(big), 5000)), when)
        archive.close()
    found = read_aes_zip(path.read_bytes(), "correct horse battery")
    assert found == {"empty.txt": b"", "notes/été.txt": "Reçu payé".encode("utf-8"), "big.bin": big}
    with pytest.raises(WrongPassword):
        read_aes_zip(path.read_bytes(), "correct horse batterx")
    with pytest.raises(ValueError):
        backup.AesZipWriter(io.BytesIO(), "")

    # The same file opens in an archive program that has nothing to do with this app.
    tar = shutil.which("tar")
    if tar is None or "bsdtar" not in subprocess.run([tar, "--version"], capture_output=True, text=True).stdout:
        pytest.skip("no bsdtar on this machine to open the zip with")
    target = tmp_path / "opened"
    target.mkdir()
    done = subprocess.run([tar, "-xf", str(path), "--passphrase", "correct horse battery", "-C", str(target)],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert (target / "big.bin").read_bytes() == big and (target / "empty.txt").read_bytes() == b""
    refused = subprocess.run([tar, "-xf", str(path), "--passphrase", "wrong", "-C", str(target)],
                             capture_output=True, text=True)
    assert refused.returncode != 0


def test_download_full_backup(owner, db, app):
    seed_demo_data(db, today("America/Toronto"))
    db.commit()
    data_dir = app.state.settings.data_dir
    (data_dir / "uploads").mkdir()
    (data_dir / "uploads" / "quote-logo.png").write_bytes(b"\x89PNG not really a picture")
    leftovers = lambda: set(Path(tempfile.gettempdir()).glob("ridge-backup-*.zip"))  # noqa: E731
    before = leftovers()

    # Nothing can be downloaded until a backup password is set, and setting it needs the login password.
    page = owner.get("/settings").text
    assert "Set the backup password" in page and "Download full backup" not in page and ">Never" in page.replace("\n", "").replace("  ", "")
    assert "Set the backup password first" in owner.post("/settings/backup/download", {"current": TEST_PASSWORD}).text
    for form, message in (
        ({"current": "not the password", "new": BACKUP_PASSWORD, "confirm": BACKUP_PASSWORD}, "The login password is wrong"),
        ({"current": TEST_PASSWORD, "new": "short", "confirm": "short"}, "at least 12 characters"),
        ({"current": TEST_PASSWORD, "new": BACKUP_PASSWORD, "confirm": BACKUP_PASSWORD + "x"}, "do not match"),
    ):
        assert message in owner.post("/settings/backup/password", form).text
        assert get_setting(db, backup.PASSWORD_KEY, "") == ""
    saved = owner.post("/settings/backup/password", {"current": TEST_PASSWORD, "new": BACKUP_PASSWORD, "confirm": BACKUP_PASSWORD})
    assert "Backup password saved" in saved.text and "Download full backup" in saved.text

    # The download asks for the login password again.
    assert "The login password is wrong" in owner.post("/settings/backup/download", {"current": "nope"}).text
    assert get_setting(db, backup.LAST_DOWNLOAD_KEY, "") == ""
    got = owner.post("/settings/backup/download", {"current": TEST_PASSWORD})
    assert got.status_code == 200 and got.headers["content-type"] == "application/zip"
    assert f'filename="ridge-backup-{today("America/Toronto").isoformat()}.zip"' in got.headers["content-disposition"]
    assert got.headers["cache-control"] == "no-store"

    files = read_aes_zip(got.content, BACKUP_PASSWORD)
    assert set(files) == {"ridge.db", "uploads/quote-logo.png", "READ ME.txt", "spreadsheets/expenses.csv",
                          "spreadsheets/work-days.csv", "spreadsheets/payments.csv", "spreadsheets/projects.csv",
                          "spreadsheets/banking.csv"}
    with pytest.raises(WrongPassword):
        read_aes_zip(got.content, TEST_PASSWORD)          # the login password does not open it
    assert files["uploads/quote-logo.png"] == b"\x89PNG not really a picture"
    assert b"sudo ridge restore" in files["READ ME.txt"]

    # The database inside is whole and holds what the live one holds.
    copy = data_dir / "restored.db"
    copy.write_bytes(files["ridge.db"])
    restored = sqlite3.connect(copy)
    try:
        assert restored.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert restored.execute("PRAGMA journal_mode").fetchone()[0] == "delete"   # one plain file
        assert restored.execute("SELECT count(*) FROM projects").fetchone()[0] == db.scalar(select(func.count()).select_from(Project))
        assert restored.execute("SELECT count(*) FROM expenses").fetchone()[0] == db.scalar(select(func.count()).select_from(Expense))
    finally:
        restored.close()

    # The spreadsheets carry every entry, not just a period, and open in Excel (the BOM).
    expenses = files["spreadsheets/expenses.csv"].decode("utf-8")
    assert expenses.startswith("﻿Date,Project,House,Category")
    assert len(expenses.splitlines()) == 1 + db.scalar(select(func.count()).select_from(Expense))
    assert "Maple Grove" in files["spreadsheets/projects.csv"].decode("utf-8")

    # It is recorded, shown in Settings, and nothing is left behind on the server.
    assert db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "backup_download")) == 1
    db.expire_all()
    assert get_setting(db, backup.LAST_DOWNLOAD_KEY, "").startswith(str(datetime.now(timezone.utc).year))
    page = owner.get("/settings").text
    assert "Download one now" not in page and "Change the backup password" in page
    assert leftovers() == before
    assert not list(data_dir.glob("*snapshot*"))

    # The password that was set is never put on a page.
    assert BACKUP_PASSWORD not in page


def test_settings_shows_how_the_backups_stand(owner, db, app):
    data_dir = app.state.settings.data_dir
    status = backup.status(db, data_dir)
    assert status["nightly"] is None and status["downloaded"] is None and status["download_due"] and not status["has_password"]
    assert "None recorded yet" in owner.get("/settings").text

    # The nightly job on the server leaves a small note in the data folder.
    recent = (datetime.now(timezone.utc) - timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (data_dir / backup.STATUS_FILE).write_text(json.dumps({"at": recent, "file": "ridge-x.tar.gz.age", "bytes": 4096}))
    status = backup.status(db, data_dir)
    assert status["nightly"]["bytes"] == 4096 and not status["nightly"]["late"]
    page = owner.get("/settings").text
    assert "Last made" in page and "More than a day ago" not in page

    stale = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (data_dir / backup.STATUS_FILE).write_text(json.dumps({"at": stale, "file": "x", "bytes": 1}))
    assert "More than a day ago" in owner.get("/settings").text

    # A note that cannot be read is treated as no backup, never as an error page.
    (data_dir / backup.STATUS_FILE).write_text("not json")
    assert backup.status(db, data_dir)["nightly"] is None and owner.get("/settings").status_code == 200


def test_backup_pages_need_login(anon):
    for url in ("/settings/backup/download", "/settings/backup/password"):
        response = anon.post(url, data={"current": "x"}, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/login"


def test_device_name_comes_from_the_certificate():
    assert device_name("CN=Office laptop,O=Ridge devices") == "Office laptop"
    assert device_name("O=Ridge devices,CN=Owner phone") == "Owner phone"
    assert device_name(r"CN=Smith\, J phone,O=Ridge devices") == "Smith, J phone"
    assert device_name("") == "" and device_name("something else") == "something else"
    assert len(device_name("CN=" + "x" * 300)) == 80


def test_on_the_server_sessions_record_the_device(tmp_path):
    """Behind Caddy the app is in 'prod' mode: cookies are HTTPS-only and each session
    records which device's certificate it came through."""
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import Session

    from app.application import create_app
    from app.config import Settings
    from app.models import SessionRow, User

    from .conftest import TEST_HASH, log_in

    settings = Settings(env="prod", data_dir=tmp_path, timezone="America/Toronto",
                        session_idle_minutes=720, session_max_days=14, trust_proxy=True)
    application = create_app(settings)
    try:
        with Session(application.state.engine) as session:
            session.add(User(username="owner", password_hash=TEST_HASH))
            session.commit()
        # What Caddy adds to every request it passes on.
        from_caddy = {"X-Ridge-Device": "CN=Owner phone,O=Ridge devices", "X-Forwarded-For": "198.51.100.7"}
        with TestClient(application, base_url="https://books.example.test", headers=from_caddy) as client:
            answer = log_in(client)
            assert answer.status_code == 303
            cookie = answer.headers["set-cookie"]
            assert cookie.startswith("__Host-ridge_session=") and "Secure" in cookie and "HttpOnly" in cookie
            assert "SameSite=strict" in cookie and "Domain" not in cookie
            assert client.get("/").status_code == 200
            assert "Owner phone" in client.get("/settings").text
        with Session(application.state.engine) as session:
            row = session.scalar(select(SessionRow))
            assert (row.device, row.ip) == ("Owner phone", "198.51.100.7")
    finally:
        application.state.engine.dispose()
