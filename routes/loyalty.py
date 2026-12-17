"""API routes: loyalty points.

Points are never stored. What a customer earned in a year is derived from the service
bills they paid in it, so an edited, discounted or deleted bill corrects itself and
there is nothing to backfill or reconcile. Only redemptions are written down, because
nothing else records them.

Earning is service bills only — a vehicle sale does not earn — and only on a bike that
was sold here to that customer, not on an old bike they bring in. See CLAUDE.md.
"""
import re
from typing import Optional

from fastapi import Depends, HTTPException, Query
from pydantic import BaseModel, Field

from database import verify_token, require_admin, oids, obj_id, utcnow, ist_now
from routers import api_router
from routes.followups import _mobile10

# Set by server.py's lifespan (and by tests/conftest.py) once Mongo is connected.
db = None
fs = None

# 20% back: ₹100 of service billing earns 1 point, and a point is worth ₹20 (owner, Dec 2026).
# Change both together — the UI reads them off the API rather than hardcoding them.
RUPEES_PER_POINT = 100
POINT_VALUE      = 20

_OID_RE = re.compile(r"^[0-9a-fA-F]{24}$")


class RedeemCreate(BaseModel):
    customer_id: str   = Field(..., pattern=r"^[0-9a-fA-F]{24}$")
    year:        int   = Field(..., ge=2000, le=2100)
    points:      int   = Field(..., gt=0)
    notes:       Optional[str] = Field("", max_length=200)


def _points(spend: float) -> int:
    """Floor on the year's total, not per bill — three ₹99 bills still earn 2 points."""
    return int(max(0.0, spend) // RUPEES_PER_POINT)


def _plate(s) -> str:
    """'ka-07 ab 1234' → 'KA07AB1234', so spacing and dashes never break a match."""
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())


async def _sold_bikes(session=None) -> dict:
    """Owner's rule (Dec 2026): points are earned only on the bike bought here, not on an
    old bike the same customer brings in. {"V:<reg no>" / "C:<chassis>": [(customer_id,
    mobile10)]} for every sale, so a bill is matched to the sold bike first and then to
    its buyer. A deleted sale removes its bike."""
    out: dict = {}
    async for s in db.sales.find({}, {"customer_id": 1, "customer_mobile": 1, "vehicle_number": 1,
                                      "chassis_number": 1}, session=session):
        buyer = (str(s.get("customer_id") or ""), _mobile10(s.get("customer_mobile")))
        for kind, val in (("V", s.get("vehicle_number")), ("C", s.get("chassis_number"))):
            if _plate(val):
                out.setdefault(f"{kind}:{_plate(val)}", []).append(buyer)
    return out


def _bill_is_for_sold_bike(bill: dict, job: dict, sold: dict) -> bool:
    """The bill's bike (reg no on the bill or job card, or the job's chassis) was sold here
    to this same customer, matched on customer id or 10-digit mobile."""
    keys = {f"V:{_plate(bill.get('vehicle_number'))}", f"V:{_plate(job.get('vehicle_number'))}",
            f"C:{_plate(job.get('chassis_number'))}"} - {"V:", "C:"}
    cid, mob = (bill.get("customer_id") or "").strip(), _mobile10(bill.get("customer_mobile"))
    return any(b_cid == cid or (len(mob) == 10 and b_mob == mob)
               for k in keys for b_cid, b_mob in sold.get(k, []))


async def _earned(year: int, session=None) -> dict:
    """{customer_id: {"spend": float, "bills": int}} for one calendar year.

    `bill_date` is stored for display as '07 Dec 2026', so the year is matched on the
    last four characters instead of a date range. `net_total` is what the customer
    actually paid; older bills without it fall back to `grand_total`.

    shortcut: reads every bill of the year on each call. Fine at a few thousand bills a
    year; store an ISO bill date and index it if the page ever feels slow.
    """
    out: dict = {}
    sold = await _sold_bikes(session)
    bills = await db.service_bills.find(
        {"bill_date": {"$regex": rf"\s{year}$"}},
        {"customer_id": 1, "customer_mobile": 1, "vehicle_number": 1, "job_id": 1,
         "net_total": 1, "grand_total": 1},
        session=session,
    ).to_list(None)
    # Bills carry the reg no but not the chassis; the job card has both
    job_ids = [obj_id(b["job_id"]) for b in bills if _OID_RE.match(str(b.get("job_id") or ""))]
    jobs = {str(j["_id"]): j async for j in db.service_jobs.find(
        {"_id": {"$in": job_ids}}, {"vehicle_number": 1, "chassis_number": 1}, session=session)}
    for b in bills:
        cid = (b.get("customer_id") or "").strip()
        if not cid:
            continue                       # no customer on the bill, nothing to credit
        if not _bill_is_for_sold_bike(b, jobs.get(str(b.get("job_id") or ""), {}), sold):
            continue                       # a bike not bought here, or bought by someone else
        row = out.setdefault(cid, {"spend": 0.0, "bills": 0})
        # A bill paid fully by points or discount has net_total 0 and earns nothing; only a missing field falls back
        paid = b.get("net_total") if b.get("net_total") is not None else b.get("grand_total")
        row["spend"] += float(paid or 0)
        row["bills"] += 1
    return out


async def _redeemed(year: int, session=None) -> dict:
    """{customer_id: points already taken from that year's pot}: standalone redemptions
    plus points applied on service bills (`points_redeemed` / `points_year` on the bill),
    so editing or deleting such a bill returns its points with no ledger to fix."""
    out: dict = {}
    async for r in db.loyalty_redemptions.find({"year": year}, {"customer_id": 1, "points": 1}, session=session):
        cid = r.get("customer_id") or ""
        out[cid] = out.get(cid, 0) + int(r.get("points") or 0)
    async for b in db.service_bills.find({"points_year": year, "points_redeemed": {"$gt": 0}},
                                         {"customer_id": 1, "points_redeemed": 1}, session=session):
        cid = b.get("customer_id") or ""
        out[cid] = out.get(cid, 0) + int(b.get("points_redeemed") or 0)
    return out


async def _balance(customer_id: str, year: int, session=None) -> int:
    spend = (await _earned(year, session)).get(customer_id, {}).get("spend", 0.0)
    return _points(spend) - (await _redeemed(year, session)).get(customer_id, 0)


def bill_points_year(bill_year: int) -> int:
    """Owner's rule (Dec 2026): a bill can only spend last year's points; older pots expire."""
    return bill_year - 1


@api_router.get("/loyalty/balance/{customer_id}")
async def customer_balance(customer_id: str, current_user=Depends(verify_token)):
    """What the service bill modal can spend for one customer (PAGE_ACCESS: loyalty or service)."""
    if not _OID_RE.match(customer_id):
        raise HTTPException(status_code=400, detail="Invalid customer id")
    year = bill_points_year(ist_now().year)
    balance = await _balance(customer_id, year)
    return {"year": year, "balance": balance, "point_value": POINT_VALUE,
            "value": max(0, balance) * POINT_VALUE}


@api_router.get("/loyalty")
async def list_loyalty(
    year: Optional[int] = Query(None, ge=2000, le=2100),
    current_user=Depends(verify_token),
):
    """Every customer with service billing or a redemption in the year."""
    year = year or ist_now().year
    earned   = await _earned(year)
    redeemed = await _redeemed(year)

    ids = set(earned) | set(redeemed)
    names = {}
    if ids:
        docs = await db.customers.find(
            {"_id": {"$in": [obj_id(i) for i in ids if _OID_RE.match(i)]}},
            {"name": 1, "mobile": 1},
        ).to_list(None)
        names = {str(d["_id"]): d for d in docs}

    rows = []
    for cid in ids:
        e       = earned.get(cid, {"spend": 0.0, "bills": 0})
        points  = _points(e["spend"])
        used    = redeemed.get(cid, 0)
        c       = names.get(cid) or {}
        rows.append({
            "customer_id": cid,
            # A bill outlives the customer record it was raised against.
            "name":        c.get("name") or "(deleted customer)",
            "mobile":      c.get("mobile", ""),
            "spend":       round(e["spend"], 2),
            "bills":       e["bills"],
            "earned":      points,
            "redeemed":    used,
            "balance":     points - used,
            "value":       (points - used) * POINT_VALUE,
        })
    rows.sort(key=lambda r: (-r["balance"], -r["spend"], r["name"]))
    return {
        "year": year,
        "rupees_per_point": RUPEES_PER_POINT,
        "point_value": POINT_VALUE,
        "rows": rows,
    }


@api_router.get("/loyalty/redemptions")
async def list_redemptions(
    year:        Optional[int] = Query(None, ge=2000, le=2100),
    customer_id: Optional[str] = Query(None),
    current_user=Depends(verify_token),
):
    query: dict = {}
    if year:        query["year"] = year
    if customer_id: query["customer_id"] = customer_id
    docs = await db.loyalty_redemptions.find(query).sort("redeemed_at", -1).to_list(500)
    return oids(docs)


@api_router.post("/loyalty/redeem", status_code=201)
async def redeem_points(body: RedeemCreate, current_user=Depends(verify_token)):
    """Spend points off-bill (free labour, a part, cash). Points can also be applied as a
    discount on a service bill — see create_service_bill.

    shortcut: the balance is checked then written without a lock, so two people
    redeeming for the same customer in the same second could both pass. One shop, one
    counter; a wrong entry is visible and can be deleted.
    """
    pot = bill_points_year(ist_now().year)   # same rule as bills: last year's pot only
    if body.year != pot:
        raise HTTPException(status_code=400, detail=f"Only {pot} points can be redeemed now")
    balance = await _balance(body.customer_id, body.year)
    if body.points > balance:
        raise HTTPException(
            status_code=409,
            detail=f"Only {balance} point{'' if balance == 1 else 's'} left for {body.year}",
        )
    customer = await db.customers.find_one({"_id": obj_id(body.customer_id)}, {"name": 1, "mobile": 1})
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")
    doc = {
        "customer_id":     body.customer_id,
        "customer_name":   customer.get("name", ""),
        "customer_mobile": customer.get("mobile", ""),
        "year":            body.year,
        "points":          body.points,
        "value":           body.points * POINT_VALUE,
        "notes":           (body.notes or "").strip(),
        "redeemed_at":     utcnow().isoformat(),
        "redeemed_on":     ist_now().strftime("%d %b %Y"),
        "redeemed_by":     current_user.get("name", ""),
    }
    result = await db.loyalty_redemptions.insert_one(doc)
    doc["id"] = str(result.inserted_id); doc.pop("_id", None)
    doc["balance"] = balance - body.points
    return doc


@api_router.delete("/loyalty/redemptions/{redemption_id}")
async def delete_redemption(redemption_id: str, current_user=Depends(require_admin)):
    """Undo a redemption entered by mistake. The points return to the balance by
    themselves, because the balance is only ever a subtraction."""
    result = await db.loyalty_redemptions.delete_one({"_id": obj_id(redemption_id)})
    if not result.deleted_count:
        raise HTTPException(status_code=404, detail="Redemption not found")
    return {"message": "Deleted"}
