"""The full backup must bring back every byte, and a bad backup must change nothing."""
import io
import json
import zipfile
from datetime import datetime

import bson
import pytest
from bson import Int64, ObjectId
from fastapi.testclient import TestClient

import database
import routes.backup as backup
import server

KEY = {"X-Backup-Key": "k" * 64}


@pytest.fixture
def app(mongo, monkeypatch):
    db, run = mongo
    calls = []

    async def ensure():
        calls.append(1)
    monkeypatch.setitem(server.app.state._state, "ensure_indexes", ensure)
    monkeypatch.setattr(backup, "BACKUP_KEY", KEY["X-Backup-Key"])
    owner = {"_id": ObjectId(), "username": "owner", "name": "Owner", "role": "owner", "status": "active",
             "password": "$2b$12$hash"}
    photo, broken_up = ObjectId(), 300
    run(db.users.insert_one(owner))
    run(db.customers.insert_many([
        {"name": "ರವಿ ಕುಮಾರ್ 🏍", "mobile": "9876543210", "notes": '=1+1 "quoted"\n\tline two  ', "tags": ["VIP", ""], "dob": None},
        {"name": "Asha", "added_later_field": {"deep": [{"x": 1.10}, True, Int64(2 ** 40)]}, "at": datetime(2026, 1, 2, 3, 4, 5, 678000)}]))
    run(db.counters.insert_one({"_id": "invoice", "seq": 41}))
    run(db["a_future_collection"].insert_one({"kept": "without being listed anywhere"}))
    run(db["fs.files"].insert_one({"_id": photo, "filename": "id proof.jpg", "length": 700, "chunkSize": broken_up,
                                   "metadata": {"content_type": "image/jpeg"}}))
    run(db["fs.chunks"].insert_many([{"files_id": photo, "n": i, "data": bytes([i]) * size}
                                     for i, size in enumerate((300, 300, 100))]))
    c = TestClient(server.app, headers={"Authorization": "Bearer " + database.create_token({"sub": str(owner["_id"])})})
    c.index_calls = calls
    return db, run, c


def _state(db, run):
    """Every document of every collection, as exact BSON bytes."""
    return {n: sorted(bson.encode(d) for d in run(db[n].find({}).to_list(None)))
            for n in run(db.list_collection_names()) if run(db[n].count_documents({}))}


def _restore(c, *zips, **form):
    return c.post("/api/backup/restore", data={"confirm": "RESTORE", **form},
                  files=[("files", (f"b{i}.zip", z, "application/zip")) for i, z in enumerate(zips)])


def _wreck(db, run):
    """Lose and change data everywhere, keeping only the login that performs the restore."""
    run(db.customers.delete_many({}))
    run(db.customers.insert_one({"name": "entered after the backup"}))
    run(db.counters.update_one({"_id": "invoice"}, {"$set": {"seq": 99}}))
    run(db["a_future_collection"].drop())
    run(db["fs.files"].drop())
    run(db["fs.chunks"].drop())
    run(db.debts.insert_one({"created": "after the backup"}))


def test_full_backup_restores_every_byte(app):
    db, run, c = app
    before = _state(db, run)
    z = c.get("/api/backup/full").content
    assert {n[:-5] for n in zipfile.ZipFile(io.BytesIO(z)).namelist() if n.endswith(".bson")} == set(before)
    _wreck(db, run)
    assert _state(db, run) != before
    r = _restore(c, z)
    assert r.status_code == 200, r.text
    assert _state(db, run) == before
    assert r.json()["records"] == sum(len(v) for v in before.values()) and c.index_calls


def test_nightly_files_restore_every_byte(app, monkeypatch):
    db, run, c = app
    monkeypatch.setattr(backup, "_PHOTO_PART_BYTES", 500)      # force several photo files
    before = _state(db, run)
    main = c.get("/api/backup/auto/full", headers=KEY).content
    parts, after = [], ""
    while (r := c.get("/api/backup/auto/photos", params={"after": after}, headers=KEY)).status_code == 200:
        parts.append(r.content)
        after = r.headers["x-last-photo"]
    assert r.status_code == 204 and len(parts) == 2
    _wreck(db, run)
    wrecked = _state(db, run)

    r = _restore(c, main, parts[0])                            # a photo file was forgotten
    assert r.status_code == 409 and r.json()["detail"] == {"error": "missing_photos", "count": 1}
    assert _state(db, run) == wrecked

    r = _restore(c, parts[1], main, parts[0], parts[0])        # any order, one chosen twice
    assert r.status_code == 200, r.text
    assert _state(db, run) == before

    run(db.customers.delete_many({}))                          # photos still in the app need no photo file
    assert _restore(c, main).status_code == 200
    assert _state(db, run) == before


def test_bad_restore_changes_nothing(app, monkeypatch):
    db, run, c = app
    before = _state(db, run)
    z = c.get("/api/backup/full").content

    def rezip(change):
        src, out = zipfile.ZipFile(io.BytesIO(z)), io.BytesIO()
        with zipfile.ZipFile(out, "w") as dst:
            for n in src.namelist():
                dst.writestr(n, change(n, src.read(n)))
        return out.getvalue()
    one_letter = rezip(lambda n, b: b.replace(b"Asha", b"Isha"))
    one_missing = rezip(lambda n, b: bson.encode(next(bson.decode_iter(b))) if n == "customers.bson" else b)
    flipped = bytearray(z)
    flipped[z.index(b"\x01" * 300) + 5] ^= 1                   # disk damage inside a photo

    assert _restore(c, one_letter).status_code == 400
    assert _restore(c, one_missing).status_code == 400
    assert _restore(c, bytes(flipped)).status_code == 500
    assert _restore(c, z[:-200]).status_code == 400            # cut-off download
    assert _restore(c, z, z).status_code == 400
    assert _restore(c, c.get("/api/backup/export").content).status_code == 400
    assert _restore(c, z, confirm="yes").status_code == 400

    # The database itself loses a word while loading: caught by reading everything back
    load = backup._load_collection

    async def lossy(zf, name, seen):
        out = await load(zf, name, seen)
        if name == "customers":
            await db[backup._TMP + name].update_one({"name": "Asha"}, {"$set": {"name": "Ash"}})
        return out
    monkeypatch.setattr(backup, "_load_collection", lossy)
    assert _restore(c, z).status_code == 500
    assert _state(db, run) == before                           # live data intact, no leftovers


def test_full_backup_is_owner_or_key_only(app):
    db, run, c = app
    staff = {"_id": ObjectId(), "username": "s", "role": "staff", "status": "active",
             "allowed_pages": ["dashboard", "import"]}
    run(db.users.insert_one(staff))
    s = TestClient(server.app, headers={"Authorization": "Bearer " + database.create_token({"sub": str(staff["_id"])})})
    assert s.get("/api/backup/full").status_code == 403 and _restore(s, b"x").status_code == 403
    anon = TestClient(server.app)
    for path in ("full", "auto/full", "auto/photos"):
        assert anon.get(f"/api/backup/{path}").status_code == 401
    assert json.loads(zipfile.ZipFile(io.BytesIO(c.get("/api/backup/full").content)).read("manifest.json"))["format"] == backup._FULL_FORMAT
