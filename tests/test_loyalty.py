import pytest
from bson import ObjectId
from fastapi import HTTPException

import routes.loyalty as loyalty
from conftest import OWNER

CUST  = "6500000000000000000000a1"
OTHER = "6500000000000000000000b2"


BIKE = {CUST: "KA07AB1234", OTHER: "KA07CD5678"}   # the bike each one bought here


@pytest.fixture(autouse=True)
def _bikes_sold_here(mongo):
    """Points are earned only on the bike bought here (owner's rule), so each test
    customer bought one, and _bill() services that bike unless told otherwise."""
    db, run = mongo
    run(db.sales.insert_many([
        {"customer_id": CUST,  "customer_mobile": "9876543210", "vehicle_number": BIKE[CUST], "chassis_number": "MBLCH0001"},
        {"customer_id": OTHER, "customer_mobile": "9123456780", "vehicle_number": BIKE[OTHER]},
    ]))


def _bill(customer_id, bill_date, net, vehicle=None):
    return {"customer_id": customer_id, "bill_date": bill_date,
            "vehicle_number": BIKE.get(customer_id, "") if vehicle is None else vehicle,
            "net_total": net, "grand_total": net + 500}


def test_points_floor_on_the_year_total_not_per_bill():
    assert loyalty._points(0)    == 0
    assert loyalty._points(99)   == 0
    assert loyalty._points(100)  == 1
    assert loyalty._points(297)  == 2      # three ₹99 bills together, not 0
    assert loyalty._points(-50)  == 0      # a refunded year never goes negative


def test_earn_redeem_and_undo(mongo):
    db, run = mongo

    async def go():
        await db.customers.insert_one({"_id": ObjectId(CUST), "name": "Ravi Kumar", "mobile": "9876543210"})
        await db.service_bills.insert_many([
            _bill(CUST,  "03 Feb 2026", 2400),
            _bill(CUST,  "17 Nov 2026", 1150),
            _bill(CUST,  "09 Dec 2025", 5000),    # previous year, must not count
            _bill("",    "17 Nov 2026", 9000),    # no customer on the bill, cannot be credited
            _bill(OTHER, "17 Nov 2026",   80),    # under ₹100, earns nothing
        ])

        # ₹3,550 billed in 2026 → 35 points → ₹175
        page = await loyalty.list_loyalty(year=2026, current_user=OWNER)
        row  = next(r for r in page["rows"] if r["customer_id"] == CUST)
        assert (row["spend"], row["bills"], row["earned"], row["balance"]) == (3550.0, 2, 35, 35)
        assert row["value"] == 35 * loyalty.POINT_VALUE == 700
        assert page["point_value"] == 20 and page["rupees_per_point"] == 100

        # The ₹80 customer is listed but has earned nothing; the blank-customer bill is gone
        assert next(r for r in page["rows"] if r["customer_id"] == OTHER)["earned"] == 0
        assert sum(r["bills"] for r in page["rows"]) == 3

        # Last year is its own pot: ₹5,000 → 50 points, untouched by anything above
        prev = await loyalty.list_loyalty(year=2025, current_user=OWNER)
        assert next(r for r in prev["rows"] if r["customer_id"] == CUST)["balance"] == 50

    run(go())


def test_only_the_bike_sold_here_earns(mongo):
    db, run = mongo
    WALKIN = "6500000000000000000000c3"    # service customer who never bought a bike here
    SECOND = "6500000000000000000000d4"    # CUST's mobile under a second customer record

    async def go():
        job = await db.service_jobs.insert_one({"vehicle_number": "", "chassis_number": "mblch 0001"})
        await db.service_bills.insert_many([
            _bill(CUST,   "01 Nov 2026", 3000, vehicle="KA05ZZ9999"),          # CUST's old bike: no points
            _bill(CUST,   "02 Nov 2026",  700, vehicle="ka-07 ab 1234"),       # the sold bike, typed loosely
            {**_bill(CUST, "03 Nov 2026", 300, vehicle=""), "job_id": str(job.inserted_id)},   # by chassis on the job card
            _bill(OTHER,  "04 Nov 2026", 2000, vehicle=BIKE[CUST]),            # someone else's bike: no points
            {**_bill(SECOND, "05 Nov 2026", 500, vehicle=BIKE[CUST]), "customer_mobile": "+91 98765 43210"},
            {**_bill(WALKIN, "06 Nov 2026", 5000, vehicle="KA01XY0001"), "customer_mobile": "9000000001"},
        ])
        assert await loyalty._balance(CUST, 2026) == 10        # ₹700 + ₹300, not the old bike's ₹3,000
        assert await loyalty._balance(OTHER, 2026) == 0
        assert await loyalty._balance(SECOND, 2026) == 5       # same buyer by mobile, same bike
        assert await loyalty._balance(WALKIN, 2026) == 0
        page = await loyalty.list_loyalty(year=2026, current_user=OWNER)
        assert WALKIN not in {r["customer_id"] for r in page["rows"]}

        # Selling them that bike makes its service billing count, with no backfill
        await db.sales.insert_one({"customer_id": WALKIN, "customer_mobile": "9000000001", "vehicle_number": "KA01XY0001"})
        assert await loyalty._balance(WALKIN, 2026) == 50

    run(go())


def test_bill_paid_fully_by_points_earns_nothing(mongo):
    db, run = mongo

    async def go():
        await db.service_bills.insert_many([
            {"customer_id": CUST, "vehicle_number": BIKE[CUST], "bill_date": "17 Nov 2026", "net_total": 0, "grand_total": 1000},
            {"customer_id": CUST, "vehicle_number": BIKE[CUST], "bill_date": "18 Nov 2026", "grand_total": 300},   # old bill, no net_total
        ])
        assert await loyalty._balance(CUST, 2026) == 3

    run(go())


def test_a_deleted_bill_takes_its_points_with_it(mongo):
    db, run = mongo

    async def go():
        await db.customers.insert_one({"_id": ObjectId(CUST), "name": "Ravi Kumar", "mobile": "9876543210"})
        await db.service_bills.insert_one(_bill(CUST, "17 Nov 2026", 2000))
        assert await loyalty._balance(CUST, 2026) == 20
        await db.service_bills.delete_many({"customer_id": CUST})
        assert await loyalty._balance(CUST, 2026) == 0

    run(go())


# ── Points spent on a service bill ────────────────────────────────────────────
# Owner's rules (Dec 2026): a bill spends last year's points only, ₹20 a point, taken
# post-GST like the bill discount, no cap beyond the balance and the bill itself.

import models
import routes.service_bills as sb
from database import ist_now

LAST = ist_now().year - 1


async def _setup(db, last_year_spend=2000):
    """Customer with 20 points from last year, a part in stock and an open job."""
    await db.customers.insert_one({"_id": ObjectId(CUST), "name": "Ravi Kumar", "mobile": "9876543210"})
    await db.service_bills.insert_one(_bill(CUST, f"10 Mar {LAST}", last_year_spend))
    await db.spare_parts.insert_one({"part_number": "OIL-1", "name": "OIL-1", "stock": 5,
                                     "reorder_level": 0, "stock_log": []})
    res = await db.service_jobs.insert_one({"job_number": "SRV-000009", "customer_id": CUST,
                                            "customer_name": "Ravi Kumar", "status": "in_progress"})
    return str(res.inserted_id)


def _body(job_id, points=None):
    return models.ServiceBillCreate(
        job_id=job_id, points_redeemed=points,   # the UI sends labour as a row
        items=[models.BillLineItem(description="OIL-1", part_number="OIL-1", qty=1, unit_price=900)])


def _data(resp):
    import json
    return json.loads(resp.body) if hasattr(resp, "body") else resp


def test_bill_redeem_create_edit_delete_moves_balance_symmetrically(mongo):
    db, run = mongo

    async def go():
        job_id = await _setup(db)
        bal = await loyalty.customer_balance(CUST, current_user=OWNER)
        assert (bal["year"], bal["balance"], bal["value"]) == (LAST, 20, 400)

        bill = _data(await sb.create_service_bill(_body(job_id, points=8), current_user=OWNER))
        assert bill["grand_total"] == 900
        assert (bill["points_redeemed"], bill["points_year"], bill["points_value"]) == (8, LAST, 160)
        assert bill["net_total"] == 740                      # post-GST: tax lines untouched
        assert await loyalty._balance(CUST, LAST) == 12

        # Edit up, edit down, edit without the field keeps what is there
        await sb.update_service_bill(bill["id"], _body(job_id, points=20), current_user=OWNER)
        assert await loyalty._balance(CUST, LAST) == 0
        await sb.update_service_bill(bill["id"], _body(job_id, points=5), current_user=OWNER)
        assert await loyalty._balance(CUST, LAST) == 15
        upd = _data(await sb.update_service_bill(bill["id"], _body(job_id), current_user=OWNER))
        assert (upd["points_redeemed"], upd["net_total"]) == (5, 800)

        # Delete gives the points back, like stock
        await sb.delete_service_bill(bill["id"], current_user=OWNER)
        assert await loyalty._balance(CUST, LAST) == 20
        assert (await db.spare_parts.find_one({"part_number": "OIL-1"}))["stock"] == 5

    run(go())


def test_bill_redeem_over_balance_or_over_bill_writes_nothing(mongo):
    db, run = mongo

    async def go():
        job_id = await _setup(db)

        with pytest.raises(HTTPException) as e:            # 21 > 20 points
            await sb.create_service_bill(_body(job_id, points=21), current_user=OWNER)
        assert e.value.status_code == 409
        with pytest.raises(HTTPException) as e:            # ₹4,000 of points on a ₹900 bill
            await sb.create_service_bill(_body(job_id, points=200), current_user=OWNER)
        assert e.value.status_code == 400
        assert await db.service_bills.count_documents({"job_id": job_id}) == 0
        assert (await db.spare_parts.find_one({"part_number": "OIL-1"}))["stock"] == 5
        assert await loyalty._balance(CUST, LAST) == 20

        # A short edit leaves the old bill, its points and its stock alone
        bill = _data(await sb.create_service_bill(_body(job_id, points=10), current_user=OWNER))
        await loyalty.redeem_points(loyalty.RedeemCreate(customer_id=CUST, year=LAST, points=6),
                                    current_user=OWNER)       # off-bill, same pot → 4 left
        with pytest.raises(HTTPException) as e:
            await sb.update_service_bill(bill["id"], _body(job_id, points=15), current_user=OWNER)
        assert e.value.status_code == 409
        kept = await db.service_bills.find_one({"job_id": job_id})
        assert (kept["points_redeemed"], kept["net_total"]) == (10, 700)
        assert (await db.spare_parts.find_one({"part_number": "OIL-1"}))["stock"] == 4
        # 14 is exactly the 10 already on the bill plus the 4 left
        await sb.update_service_bill(bill["id"], _body(job_id, points=14), current_user=OWNER)
        assert await loyalty._balance(CUST, LAST) == 0

        # This year's pot is not spendable on a bill yet
        page = await loyalty.list_loyalty(year=LAST, current_user=OWNER)
        assert next(r for r in page["rows"] if r["customer_id"] == CUST)["redeemed"] == 20

    run(go())


def test_off_bill_redeem_spends_last_years_pot_only_and_undoes(mongo):
    db, run = mongo

    async def go():
        await db.customers.insert_one({"_id": ObjectId(CUST), "name": "Ravi Kumar", "mobile": "9876543210"})
        await db.service_bills.insert_many([
            _bill(CUST, f"09 Dec {LAST}", 5000),       # last year: 50 points, spendable
            _bill(CUST, f"03 Feb {LAST + 1}", 3500),   # this year: 35 points, still being earned
        ])

        out = await loyalty.redeem_points(
            loyalty.RedeemCreate(customer_id=CUST, year=LAST, points=10, notes="Free labour"), current_user=OWNER)
        assert out["balance"] == 40 and out["value"] == 200
        assert await loyalty._balance(CUST, LAST + 1) == 35          # this year untouched

        for year, points in ((LAST, 41), (LAST + 1, 1), (LAST - 1, 1)):   # over balance, this year, expired
            with pytest.raises(HTTPException) as e:
                await loyalty.redeem_points(
                    loyalty.RedeemCreate(customer_id=CUST, year=year, points=points), current_user=OWNER)
            assert e.value.status_code == (409 if year == LAST else 400)

        # Undo puts the points back, because the balance is only ever a subtraction
        await loyalty.delete_redemption(out["id"], current_user=OWNER)
        assert await loyalty._balance(CUST, LAST) == 50

    run(go())
