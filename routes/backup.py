"""API routes: backup (split out of server.py; code moved verbatim)."""
import asyncio
import hashlib
import json
import math
import os
import re
import secrets
import tempfile
import zipfile
from datetime import datetime
from typing import List, Optional
import bson
from fastapi import Depends, File, Form, HTTPException, Header, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from database import require_admin, obj_id, oids, paginate_params, ist_now, utcnow
from common import _AUDIT_COLLECTIONS
from routers import api_router

# Set by server.py's lifespan (and by tests/conftest.py) once Mongo is connected.
db = None
fs = None

# ═══════════════════════════════════════════════════════════════════════════════
#  Full Data Backup Export
# ═══════════════════════════════════════════════════════════════════════════════

@api_router.get("/backup/export")
async def export_backup(current_user=Depends(require_admin)):
    """
    Readable copy: the main collections as Excel files, chosen columns only.
    Not restorable in full — that is /backup/full.
    One file per entity — ready to re-import via the Import page.
    """
    zip_bytes, filename = await _build_backup_zip()
    headers_resp = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Content-Type": "application/zip",
    }
    return StreamingResponse(iter([zip_bytes]), headers=headers_resp, media_type="application/zip")


@api_router.get("/audit-log")
async def list_audit_log(
    entity: Optional[str] = Query(None),
    entity_id: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    p=Depends(paginate_params),
    current_user=Depends(require_admin),
):
    """Owner-only change history, newest first. search matches the bill/record number or username."""
    q: dict = {}
    if entity in _AUDIT_COLLECTIONS:
        q["entity"] = entity
    if entity_id:
        q["entity_id"] = entity_id
    if search:
        esc = re.escape(search.strip())
        q["$or"] = [{"ref": {"$regex": esc, "$options": "i"}}, {"user": {"$regex": esc, "$options": "i"}}]
    docs  = await db.audit_log.find(q).sort("at", -1).skip(p["skip"]).limit(p["limit"]).to_list(p["limit"])
    total = await db.audit_log.count_documents(q)
    return JSONResponse(content=oids(docs), headers={"X-Total-Count": str(total)})


BACKUP_KEY = os.getenv("BACKUP_KEY", "").strip()

def _check_backup_key(x_backup_key: str):
    if len(BACKUP_KEY) < 32:
        raise HTTPException(status_code=404, detail="Not found")
    if not secrets.compare_digest(x_backup_key.encode(), BACKUP_KEY.encode()):
        raise HTTPException(status_code=401, detail="Bad backup key")

@api_router.get("/backup/auto")
async def auto_backup(x_backup_key: str = Header("")):
    """Same ZIP as /backup/export, for the nightly Google Drive script (google-drive-backup.gs).
    Authorised by the BACKUP_KEY env var instead of a login; off when BACKUP_KEY is unset."""
    _check_backup_key(x_backup_key)
    zip_bytes, filename = await _build_backup_zip()
    return StreamingResponse(iter([zip_bytes]), media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="{filename}"'})


# ═══════════════════════════════════════════════════════════════════════════════
#  FULL BACKUP + RESTORE — every collection, every field, photos included
#  The Excel ZIP above is for reading; it keeps chosen columns only and cannot be restored.
#  Each collection is stored as <name>.bson (the mongodump format), so ids, dates, number
#  types and nested bill lines come back exactly. manifest.json holds a count and a
#  fingerprint per collection, which the restore checks before it replaces anything.
# ═══════════════════════════════════════════════════════════════════════════════

_FULL_FORMAT      = "mmmotors-full-1"
_CHUNKS           = "fs.chunks"            # GridFS photo bytes
_TMP              = "_restore_"            # restored data waits here until it is verified
_PHOTO_PART_BYTES = 20 * 1024 * 1024       # Apps Script refuses downloads over 50 MB
_BATCH_BYTES      = 4 * 1024 * 1024
_restore_lock     = asyncio.Lock()


class _Tally:
    """Document count plus an order-independent fingerprint of the exact stored bytes."""
    def __init__(self):
        self.count, self._sum = 0, 0

    def add(self, raw: bytes):
        self.count += 1
        self._sum = (self._sum + int.from_bytes(hashlib.sha256(raw).digest(), "big")) % (1 << 256)

    def as_dict(self) -> dict:
        return {"count": self.count, "sha256": f"{self._sum:064x}"}


async def _dump_collection(zf, name: str, cursor, max_bytes: int = 0):
    """Stream a cursor into <name>.bson. Returns (tally, last _id). max_bytes 0 = no limit."""
    tally, last, size = _Tally(), None, 0
    info = zipfile.ZipInfo(f"{name}.bson")
    info.compress_type = zipfile.ZIP_STORED if name == _CHUNKS else zipfile.ZIP_DEFLATED   # photos are already compressed
    with zf.open(info, "w", force_zip64=True) as out:
        async for doc in cursor:
            raw = bson.encode(doc)
            out.write(raw)
            tally.add(raw)
            last, size = doc["_id"], size + len(raw)
            if max_bytes and size >= max_bytes:
                break
    return tally, last


def _write_manifest(zf, collections: dict):
    zf.writestr("manifest.json", json.dumps(
        {"format": _FULL_FORMAT, "created_at": utcnow().isoformat(), "collections": collections}, indent=1))


def _zip_response(path: str, prefix: str, headers: dict = None):
    name = f"{prefix}_{ist_now().strftime('%Y-%m-%d_%H%M')}.zip"
    return FileResponse(path, media_type="application/zip", filename=name, headers=headers,
                        background=BackgroundTask(os.unlink, path))


async def _live_collections() -> list:
    return [n for n in await db.list_collection_names() if not n.startswith(("system.", _TMP))]


async def _full_zip(photos: bool) -> str:
    """Write the full backup to a temp file (never held in memory) and return its path.

    shortcut: collections are read one after another, not at one instant, so a bill saved
    during the backup may be in it without its stock change. Use a snapshot session if the
    shop ever needs backups while billing. Counters and photo bytes go last, so a bill
    number is never reused and every listed photo has its bytes."""
    names = sorted(await _live_collections(), key=lambda n: (n == "counters", n == _CHUNKS, n))
    fd, path = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    try:
        with zipfile.ZipFile(path, "w") as zf:
            done = {}
            for name in names:
                if name == _CHUNKS and not photos:
                    continue
                tally, _ = await _dump_collection(zf, name, db[name].find({}))
                done[name] = tally.as_dict()
            _write_manifest(zf, done)
    except BaseException:
        os.unlink(path)
        raise
    return path


@api_router.get("/backup/full")
async def full_backup(current_user=Depends(require_admin)):
    """Everything in one ZIP, including photos and password hashes. Restore with /backup/restore."""
    return _zip_response(await _full_zip(photos=True), "MMMotors_Full")


@api_router.get("/backup/auto/full")
async def auto_full_backup(x_backup_key: str = Header("")):
    """Nightly: everything except photo bytes, which /backup/auto/photos hands out in parts."""
    _check_backup_key(x_backup_key)
    return _zip_response(await _full_zip(photos=False), "mmmotors_full")


@api_router.get("/backup/auto/photos")
async def auto_photo_backup(after: str = Query(""), x_backup_key: str = Header("")):
    """Nightly: the next ~20 MB of photo bytes after the given id; 204 when there are no more.
    Stored photos never change, so the Drive script only ever fetches new ones."""
    _check_backup_key(x_backup_key)
    query = {"_id": {"$gt": obj_id(after)}} if after else {}
    fd, path = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    try:
        with zipfile.ZipFile(path, "w") as zf:
            tally, last = await _dump_collection(zf, _CHUNKS, db[_CHUNKS].find(query).sort("_id", 1), _PHOTO_PART_BYTES)
            _write_manifest(zf, {_CHUNKS: tally.as_dict()})
    except BaseException:
        os.unlink(path)
        raise
    if not tally.count:
        os.unlink(path)
        return Response(status_code=204)
    return _zip_response(path, "mmmotors_photos", {"X-Last-Photo": str(last)})


async def _drop_restore_leftovers():
    for name in await db.list_collection_names():
        if name.startswith(_TMP):
            await db[name].drop()


async def _load_collection(zf, name: str, seen: set) -> tuple:
    """<name>.bson → its holding collection. Returns (tally of the file, tally of what was
    inserted); they differ only when two photo files overlap, which `seen` de-duplicates."""
    in_file, inserted, batch, size = _Tally(), _Tally(), [], 0
    with zf.open(f"{name}.bson") as f:          # zipfile checks the CRC as it reads
        for doc in bson.decode_file_iter(f):
            raw = bson.encode(doc)
            in_file.add(raw)
            if name == _CHUNKS:
                if doc["_id"] in seen:
                    continue
                seen.add(doc["_id"])
            inserted.add(raw)
            batch.append(doc)
            size += len(raw)
            if size >= _BATCH_BYTES:
                await db[_TMP + name].insert_many(batch)
                batch, size = [], 0
    if batch:
        await db[_TMP + name].insert_many(batch)
    return in_file, inserted


async def _photos_without_bytes() -> list:
    """Restored photos (fs.files) whose bytes are not all in the holding collection."""
    have = {r["_id"]: r["n"] async for r in db[_TMP + _CHUNKS].aggregate(
        [{"$group": {"_id": "$files_id", "n": {"$sum": 1}}}])}
    return [f["_id"] async for f in db[_TMP + "fs.files"].find({}, {"length": 1, "chunkSize": 1})
            if have.get(f["_id"], 0) < math.ceil(f["length"] / f["chunkSize"])]


def _open_backups(files) -> tuple:
    """Uploaded files → (data ZIP, [photo ZIPs]), each as (zipfile, its manifest collections)."""
    data, photos = [], []
    for f in files:
        try:
            zf = zipfile.ZipFile(f.file)
            manifest = json.loads(zf.read("manifest.json"))
            if manifest["format"] != _FULL_FORMAT:
                raise ValueError("unknown format")
            cols = manifest["collections"]
        except (zipfile.BadZipFile, KeyError, ValueError, TypeError):
            raise HTTPException(status_code=400, detail=f"{f.filename} is not a full backup file. "
                                "Excel backups can't be restored here.")
        (photos if set(cols) == {_CHUNKS} else data).append((zf, cols))
    if len(data) != 1:
        raise HTTPException(status_code=400, detail="Choose exactly one full backup file "
                            f"(plus any photo files); {len(data)} were chosen")
    return data[0], photos


@api_router.post("/backup/restore")
async def restore_backup(
    request: Request,
    files: List[UploadFile] = File(...),
    confirm: str = Form(""),
    allow_missing_photos: bool = Form(False),
    current_user=Depends(require_admin),
):
    """Replace ALL data with a full backup. Everything is loaded beside the live data, read
    back and compared with the backup's fingerprints first; any failure up to that point
    leaves the live data untouched."""
    if confirm != "RESTORE":
        raise HTTPException(status_code=400, detail="Type RESTORE to confirm")
    if _restore_lock.locked():
        raise HTTPException(status_code=409, detail="A restore is already running")
    async with _restore_lock:
        main, photo_parts = _open_backups(files)
        restored, swapping = {}, False
        try:
            await _drop_restore_leftovers()
            seen, expected = set(), {}
            for zf, cols in [main, *photo_parts]:
                for name, want in cols.items():
                    in_file, inserted = await _load_collection(zf, name, seen)
                    if in_file.as_dict() != want:
                        raise HTTPException(status_code=400, detail=f"The backup file is damaged ({name}). Nothing was changed.")
                    expected.setdefault(name, []).append(inserted)

            # Read every record back from the database and compare it with the backup
            for name, parts in expected.items():
                back = _Tally()
                async for doc in db[_TMP + name].find({}):
                    back.add(bson.encode(doc))
                total = sum(int(p.as_dict()["sha256"], 16) for p in parts) % (1 << 256)
                if back.as_dict() != {"count": sum(p.count for p in parts), "sha256": f"{total:064x}"}:
                    raise HTTPException(status_code=500, detail=f"{name} did not match the backup after loading. Nothing was changed.")
                restored[name] = back.count

            # Nightly backups keep photos in separate files: use the bytes still in the live
            # database for any photo not supplied, and stop if some are in neither place.
            missing = []
            if _CHUNKS not in main[1]:
                for file_id in await _photos_without_bytes():
                    async for chunk in db[_CHUNKS].find({"files_id": file_id}):
                        if chunk["_id"] not in seen:
                            seen.add(chunk["_id"])
                            await db[_TMP + _CHUNKS].insert_one(chunk)
                missing = await _photos_without_bytes()
                if missing and not allow_missing_photos:
                    raise HTTPException(status_code=409, detail={"error": "missing_photos", "count": len(missing)})
                restored[_CHUNKS] = len(seen)

            waiting = [n[len(_TMP):] for n in await db.list_collection_names() if n.startswith(_TMP)]
            for name in waiting:
                await db[_TMP + name].rename(name, dropTarget=True)
                swapping = True
            for name in set(await _live_collections()) - set(waiting):   # empty or absent in the backup
                await db[name].drop()
        except Exception as e:
            if swapping:   # keep what is loaded; running the same restore again completes it
                print(f"[MM Motors] restore stopped while switching over: {type(e).__name__}: {e}")
                raise HTTPException(status_code=500, detail="The restore stopped partway through switching over. "
                                    "Run the same restore again to finish it.")
            try:
                await _drop_restore_leftovers()
            except Exception as cleanup:
                print(f"[MM Motors] restore cleanup failed (the next restore clears it): {cleanup}")
            if isinstance(e, HTTPException):
                raise
            print(f"[MM Motors] restore failed: {type(e).__name__}: {e}")
            raise HTTPException(status_code=500, detail=f"Restore failed, nothing was changed: {str(e)[:200]}")

        # The data is in place. Indexes are rebuilt here, and again on every server start.
        warning = ""
        try:
            await db[_CHUNKS].create_index([("files_id", 1), ("n", 1)], unique=True)
            await request.app.state.ensure_indexes()
        except Exception as e:
            print(f"[MM Motors] WARNING: index rebuild after restore failed: {e}")
            warning = "All data is restored. Restart the backend on Render to finish rebuilding indexes."
        return {"restored": restored, "records": sum(restored.values()),
                "missing_photos": len(missing), "warning": warning}


async def _build_backup_zip() -> tuple[bytes, str]:
    """Build full backup ZIP. Returns (bytes, filename). Used by /backup/export."""
    import zipfile, io as _io
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment

    GOLD = 'FFB8860B'; WHITE = 'FFFFFFFF'

    def make_sheet(wb, title, rows, headers):
        ws = wb.create_sheet(title)
        for ci, h in enumerate(headers, 1):
            c = ws.cell(row=1, column=ci, value=h)
            c.font      = Font(name='Arial', bold=True, color=WHITE, size=9)
            c.fill      = PatternFill('solid', start_color=GOLD)
            c.alignment = Alignment(horizontal='center', vertical='center')
        for ri, row in enumerate(rows, 2):
            for ci, h in enumerate(headers, 1):
                val = row.get(h, '')
                if isinstance(val, (dict, list)):
                    val = str(val)
                c = ws.cell(row=ri, column=ci, value=val)
                if c.data_type == "f":   # stored text starting with "=" (e.g. from the public booking form) stays text, never a live formula
                    c.data_type = "s"
        for col in ws.columns:
            max_len = max((len(str(c.value or '')) for c in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = min(max_len + 4, 40)
        return ws

    # ── Fetch all collections ──────────────────────────────────────────────────
    (
        customers, vehicles, sales, service_jobs, parts, expenses, debts, staff,
        service_bills, parts_bills, purchase_bills, vendors, bookings, redemptions,
    ) = await asyncio.gather(
        db.customers.find({}).to_list(100000),
        db.vehicles.find({}).to_list(100000),
        db.sales.find({}).to_list(100000),
        db.service_jobs.find({}).to_list(100000),
        db.spare_parts.find({}).to_list(100000),
        db.expenses.find({}).to_list(100000),
        db.debts.find({}).to_list(100000),
        db.users.find({}, {"password": 0}).to_list(1000),
        db.service_bills.find({}).to_list(100000),
        db.parts_bills.find({}).to_list(100000),
        db.purchase_bills.find({}).to_list(100000),
        db.vendors.find({}).to_list(100000),
        db.vehicle_bookings.find({}).to_list(100000),
        db.loyalty_redemptions.find({}).to_list(100000),
    )

    # Convert ObjectIds to strings
    def clean(docs):
        out = []
        for d in docs:
            row = {}
            for k, v in d.items():
                if k == '_id': row['_id'] = str(v)
                elif hasattr(v, '__str__') and 'ObjectId' in type(v).__name__: row[k] = str(v)
                elif isinstance(v, datetime): row[k] = v.isoformat()
                elif isinstance(v, dict): row[k] = str(v)
                elif isinstance(v, list): row[k] = ', '.join(str(x) for x in v)
                else: row[k] = v
            out.append(row)
        return out

    customers_c    = clean(customers)
    vehicles_c     = clean(vehicles)
    sales_c        = clean(sales)
    service_c      = clean(service_jobs)
    parts_c        = clean(parts)
    expenses_c     = clean(expenses)
    debts_c        = clean(debts)
    staff_c        = clean(staff)

    # ── Build separate Excel files ─────────────────────────────────────────────
    def make_workbook(rows, headers, sheet_name):
        wb = Workbook(); wb.remove(wb.active)
        make_sheet(wb, sheet_name, rows, headers)
        buf = _io.BytesIO(); wb.save(buf); buf.seek(0)
        return buf.read()

    today = ist_now().strftime("%Y-%m-%d")

    files = [
        (f"customers_{today}.xlsx",    make_workbook(customers_c, ['name','mobile','care_of','email','address','tags','created_at'], 'Customers')),
        (f"vehicles_{today}.xlsx",     make_workbook(vehicles_c,  ['brand','model','variant','color','chassis_number','engine_number','vehicle_number','key_number','type','status','inbound_date','inbound_location','return_date','returned_location','customer_name','customer_mobile','created_at'], 'Vehicles')),
        (f"sales_{today}.xlsx",        make_workbook(sales_c,     ['invoice_number','sale_date','customer_name','customer_mobile','care_of','customer_address','vehicle_brand','vehicle_model','vehicle_variant','vehicle_color','vehicle_number','chassis_number','engine_number','sale_price','discount','insurance','rto','total_amount','payment_mode','nominee','status','created_at'], 'Sales')),
        (f"service_{today}.xlsx",      make_workbook(service_c,   ['job_number','check_in_date','customer_name','customer_mobile','vehicle_number','brand','model','odometer_km','complaint','technician','status','grand_total','estimated_delivery','notes','created_at'], 'Service')),
        (f"spare_parts_{today}.xlsx",  make_workbook(parts_c,     ['part_number','name','category','brand','compatible_with','stock','reorder_level','purchase_price','selling_price','gst_rate','hsn_code','location','created_at'], 'Parts')),
        (f"expenses_{today}.xlsx",     make_workbook(expenses_c,  ['date','category','sub_category','amount','description','vendor','payment_mode','receipt_no','notes','created_by','created_at'], 'Expenses')),
        (f"debts_{today}.xlsx",        make_workbook(debts_c,     ['customer_name','customer_mobile','amount','paid','balance','description','due_date','status','source','created_at'], 'Debts')),
        # Bills keep their line items as text in the "items" column
        (f"service_bills_{today}.xlsx", make_workbook(clean(service_bills), ['bill_number','bill_date','job_number','customer_name','customer_mobile','customer_gstin','vehicle_number','items','labour_charges','subtotal','gst_total','discount','net_total','payment_mode','notes','created_at'], 'Service Bills')),
        (f"parts_bills_{today}.xlsx",   make_workbook(clean(parts_bills),   ['bill_number','bill_date','customer_name','customer_mobile','customer_vehicle','items','subtotal','gst_total','discount','net_total','grand_total','payment_mode','created_at'], 'Parts Bills')),
        (f"purchase_bills_{today}.xlsx", make_workbook(clean(purchase_bills), ['bill_number','bill_date','vendor_name','vendor_gstin','items','subtotal','total_cgst','total_sgst','round_off','grand_total','notes','created_at'], 'Purchase Bills')),
        (f"vendors_{today}.xlsx",       make_workbook(clean(vendors),       ['name','gstin','phone','email','address','notes','created_at'], 'Vendors')),
        (f"vehicle_bookings_{today}.xlsx", make_workbook(clean(bookings),   ['booking_number','booking_date','customer_name','customer_mobile','brand','model','variant','color','advance_amount','payment_mode','expected_date','status','invoice_number','refund_amount','cancel_reason','notes','created_at'], 'Bike Bookings')),
        # The only loyalty data that is stored — points earned are recomputed from bills
        (f"loyalty_redemptions_{today}.xlsx", make_workbook(clean(redemptions), ['redeemed_on','customer_name','customer_mobile','year','points','value','notes','redeemed_by','redeemed_at'], 'Loyalty')),
        (f"staff_{today}.xlsx",        make_workbook(staff_c,     ['name','username','mobile','email','role','salary','join_date','status','allowed_pages','created_at'], 'Staff')),
    ]

    # ── Pack into ZIP ──────────────────────────────────────────────────────────
    zip_buf = _io.BytesIO()
    with zipfile.ZipFile(zip_buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for fname, data in files:
            zf.writestr(f"MMMotors_Backup_{today}/{fname}", data)

    zip_buf.seek(0)
    return zip_buf.read(), f"MMMotors_Backup_{today}.zip"
