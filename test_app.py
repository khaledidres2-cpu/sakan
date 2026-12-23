import io
import os
import tempfile
from datetime import date

os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp()}/test.db"
os.environ["ADMIN_PASSWORD"] = "كلمة-اختبار"

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import MetaData

import main
import common
import security
from database import engine, migrate


def set_today(monkeypatch, day):
    for module in (common, main.tenancy, main.payments, main.tenancy.ledger):
        monkeypatch.setattr(module, "today", lambda: day)


def drop_everything():
    metadata = MetaData()
    metadata.reflect(engine)
    metadata.drop_all(engine)


@pytest.fixture
def anon(monkeypatch):
    drop_everything()
    migrate()
    set_today(monkeypatch, date(2026, 4, 20))
    main.seed_if_empty()
    security._failed_logins.clear()
    return TestClient(main.app)


@pytest.fixture
def api(anon):
    token = anon.post("/api/login", json={"password": "كلمة-اختبار"}).json()["token"]
    return TestClient(main.app, headers={"Authorization": f"Bearer {token}"})


def tenant(api, name="أحمد"):
    return api.post("/api/tenants", json={"name": name}).json()["id"]


def contract(api, tenant_id, bed=1, start="2026-03-01", rent=700, **extra):
    return api.post("/api/contracts", json={
        "tenant_id": tenant_id, "bed_id": bed, "start_date": start, "monthly_rent": rent, **extra})


def housed(api, name="أحمد", **kw):
    tid = tenant(api, name)
    return tid, contract(api, tid, **kw).json()["id"]


def pay(api, tid, amount, month="2026-03", **extra):
    return api.post("/api/payments", json={
        "tenant_id": tid, "month": month, "amount": amount, **extra})


def end(api, cid, day, **extra):
    return api.post(f"/api/contracts/{cid}/end", json={"end_date": day, **extra})


def page(api, tid):
    return api.get(f"/api/tenants/{tid}").json()


def month(api, tid, m):
    return api.get(f"/api/tenants/{tid}/month?month={m}").json()


def late(api, m):
    return {x["tenant_id"]: x["owed"] for x in api.get(f"/api/late?month={m}").json()}


# ---------- الأمان ----------

def test_password_is_not_a_token(anon, api):
    assert api.get("/api/tenants").status_code == 200
    for bad in ["", "sakin2026", "x.y", "99999999999.deadbeef"]:
        assert anon.get("/api/tenants", headers={"Authorization": f"Bearer {bad}"}).status_code == 401


def test_session_expires_and_password_change_revokes(api, monkeypatch):
    real = security.time.time
    monkeypatch.setattr(security.time, "time", lambda: real() + security.SESSION_SECONDS + 1)
    assert api.get("/api/tenants").status_code == 401
    monkeypatch.undo()
    assert api.get("/api/tenants").status_code == 200
    monkeypatch.setattr(security, "ADMIN_PASSWORD", "جديدة")
    assert api.get("/api/tenants").status_code == 401


def test_login_disabled_without_password(anon, monkeypatch):
    monkeypatch.setattr(security, "ADMIN_PASSWORD", "")
    for guess in ["", "sakin2026"]:
        assert anon.post("/api/login", json={"password": guess}).status_code == 503
    assert not security.token_is_valid(security.create_token())


def test_login_rate_limit(anon):
    for _ in range(security.MAX_FAILED_LOGINS):
        assert anon.post("/api/login", json={"password": "خطأ"}).status_code == 401
    assert anon.post("/api/login", json={"password": "كلمة-اختبار"}).status_code == 429


def test_receipt_needs_signature_and_escapes(anon, api):
    tid, _ = housed(api, "<img src=x>")
    first = pay(api, tid, 100.5).json()
    second = pay(api, tid, 50).json()
    assert anon.get(f"/receipt/{first['id']}").status_code == 404
    signature = first["receipt_url"].split("?")[1]
    assert anon.get(f"/receipt/{second['id']}?{signature}").status_code == 404
    page = anon.get(first["receipt_url"])
    assert page.status_code == 200
    assert "<img src=x>" not in page.text and "&lt;img src=x&gt;" in page.text
    assert "100.50 درهم" in page.text


# ---------- الحسابات ----------

def test_partial_payments(api):
    tid, _ = housed(api)
    assert late(api, "2026-03") == {tid: 700}
    assert pay(api, tid, 100).status_code == 200
    assert late(api, "2026-03") == {tid: 600}
    assert late(api, "2026-04") == {tid: 1300}  # المتأخرات تتراكم
    assert pay(api, tid, 600.01).status_code == 400
    assert pay(api, tid, 600).status_code == 200
    assert late(api, "2026-03") == {}
    assert pay(api, tid, 1).status_code == 400
    assert api.get("/api/summary?month=2026-03").json()["total_collected"] == 700


def test_not_late_before_move_in(api):
    tid, _ = housed(api)
    assert late(api, "2026-02") == {}
    assert pay(api, tid, 700, "2026-02").status_code == 400


def test_pay_in_advance_and_backdate(api):
    tid, _ = housed(api)
    assert pay(api, tid, 700, "2026-05").status_code == 200
    assert page(api, tid)["balance"] == 1400  # المقدم لا يخفي المتأخر
    assert pay(api, tid, 700, paid_on="2026-03-02").status_code == 200
    assert page(api, tid)["payments"][0]["paid_at"].startswith("2026-03-02")
    assert pay(api, tid, 700, "2026-04", paid_on="2026-04-21").status_code == 400


@pytest.mark.parametrize("start,end_day,m,due", [
    ("2026-02-23", None, "2026-02", 107),           # 6 أيام من 28
    ("2026-02-23", None, "2026-03", 500),           # شهر كامل
    ("2026-03-31", None, "2026-03", 16),            # يوم واحد
    ("2026-01-01", "2026-04-15", "2026-04", 250),
    ("2026-01-01", "2026-03-31", "2026-03", 500),   # خرج آخر يوم
    ("2026-04-10", "2026-04-12", "2026-04", 50),    # دخل وخرج في نفس الشهر
    ("2024-02-15", None, "2024-02", 259),           # سنة كبيسة
    ("2026-02-23", None, "2026-01", 0),
    ("2026-01-01", "2026-03-15", "2026-04", 0),
])
def test_prorated_by_days(api, start, end_day, m, due):
    tid, cid = housed(api, start=start, rent=500)
    if end_day:
        assert end(api, cid, end_day).status_code == 200
    assert month(api, tid, m)["due"] == due


# ---------- المدخلات ----------

@pytest.mark.parametrize("amount,month,extra", [
    (-5, "2026-03", {}), (0, "2026-03", {}), (5, "abc", {}), (5, "2026-13", {}),
    (5, "2026-03", {"method": "<b>"}),
])
def test_invalid_payment(api, amount, month, extra):
    tid, _ = housed(api)
    response = pay(api, tid, amount, month, **extra)
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], str)


def test_contract_rules(api):
    first, cid = housed(api)
    second = tenant(api, "سالم")
    assert contract(api, first, bed=2).status_code == 400
    assert contract(api, second, bed=1).status_code == 400
    assert api.patch("/api/beds/1", json={"status": "vacant"}).status_code == 400
    assert api.patch("/api/beds/2", json={"status": "maintenance"}).status_code == 200
    assert contract(api, second, bed=2).status_code == 400
    assert contract(api, second, bed=3, start="2062-01-01").status_code == 422
    assert end(api, cid, "2026-02-28").status_code == 400
    assert end(api, cid, "2026-04-21").status_code == 400  # لم يخرج بعد
    assert api.post("/api/tenants", json={"name": "  "}).status_code == 422


# ---------- رحلة المستأجر ----------

def test_register_and_house_together(api):
    body = {"new_tenant": {"name": "علي", "id_number": "784"}, "bed_id": 1,
            "start_date": "2026-04-01", "monthly_rent": 600}
    first = api.post("/api/contracts", json=body).json()
    assert page(api, first["tenant_id"])["contract"]["unit"] == "شقة 1 · M1"
    # فشل التسكين لا يترك مستأجراً مسجلاً بلا سكن
    assert api.post("/api/contracts", json={
        **body, "new_tenant": {"name": "عمر"}}).status_code == 400
    assert [t["name"] for t in api.get("/api/tenants").json()] == ["علي"]


def test_edit_tenant(api):
    tid = tenant(api)
    full = {"name": "أحمد سالم", "phone": "0501234567", "id_number": "784-1", "nationality": "مصر",
            "id_expiry": "2027-01-01", "emergency_contact": "أخوه 055", "notes": "ليلي"}
    assert api.patch(f"/api/tenants/{tid}", json=full).status_code == 200
    assert {k: page(api, tid)[k] for k in full} == full
    other = tenant(api, "سالم")
    clash = api.patch(f"/api/tenants/{other}", json={"name": "سالم", "id_number": "784-1"})
    assert clash.status_code == 400 and "أحمد سالم" in clash.json()["detail"]
    assert api.patch(f"/api/tenants/{tid}", json={**full, "id_expiry": None}).status_code == 200
    assert page(api, tid)["id_expiry"] is None


def test_delete_tenant(api):
    tid, cid = housed(api)
    assert api.delete(f"/api/tenants/{tid}").status_code == 400  # ساكن
    end(api, cid, "2026-03-31")
    assert api.delete(f"/api/tenants/{tid}").status_code == 400  # عليه 700
    pay(api, tid, 700)
    assert api.delete(f"/api/tenants/{tid}").status_code == 200
    assert api.get("/api/tenants").json() == []
    assert api.get(f"/api/tenants/{tid}").status_code == 404
    assert len(api.get("/api/payments").json()) == 1


def test_reservation(api, monkeypatch):
    tid, cid = housed(api, start="2026-04-25")
    assert page(api, tid)["status"] == "reserved"
    apartment = first_room(api)
    assert (apartment["beds_occupied"], apartment["expected_monthly_income"]) == (0, 0)
    assert apartment["rooms"][0]["beds"][0]["contract"]["reserved"]
    assert api.get("/api/alerts").json()["arrivals"][0]["tenant"] == "أحمد"
    assert late(api, "2026-04") == {}  # لا يُطالَب قبل دخوله
    assert pay(api, tid, 100, "2026-04").status_code == 200  # عربون
    assert page(api, tid)["balance"] == 0
    assert contract(api, tenant(api, "سالم")).status_code == 400
    assert end(api, cid, "2026-04-20").status_code == 400
    set_today(monkeypatch, date(2026, 4, 25))
    assert page(api, tid)["status"] == "housed"
    assert first_room(api)["beds_occupied"] == 1


def test_cancel(api):
    tid, cid = housed(api)
    pid = pay(api, tid, 100).json()["id"]
    url = f"/api/contracts/{cid}/cancel"
    assert api.post(url).status_code == 400  # عليه دفعة
    api.post(f"/api/payments/{pid}/void", json={"reason": "خطأ"})
    assert api.post(url).status_code == 200
    assert page(api, tid)["status"] == "new" and page(api, tid)["balance"] == 0
    assert contract(api, tenant(api, "سالم")).status_code == 200


def test_void_payment(anon, api):
    tid, _ = housed(api)
    p = pay(api, tid, 700).json()
    url = f"/api/payments/{p['id']}/void"
    assert api.post(url, json={"reason": " "}).status_code == 422
    assert api.post(url, json={"reason": "مبلغ خاطئ"}).status_code == 200
    assert api.post(url, json={"reason": "مرة ثانية"}).status_code == 400
    assert late(api, "2026-03") == {tid: 700}
    assert api.get("/api/summary?month=2026-03").json()["total_collected"] == 0
    assert "ملغى: مبلغ خاطئ" in anon.get(p["receipt_url"]).text
    assert pay(api, tid, 650).json()["receipt_no"] != p["receipt_no"]


def test_correct_contract(api):
    tid, cid = housed(api)
    url = f"/api/contracts/{cid}"
    assert api.patch(url, json={"monthly_rent": 620, "start_date": "2026-03-17",
                                "deposit": 300}).status_code == 200
    assert month(api, tid, "2026-03")["due"] == 300
    assert page(api, tid)["contract"]["deposit"] == 300
    assert api.patch(url, json={"planned_end": "2026-03-01"}).status_code == 400
    assert api.patch(url, json={"planned_end": "2026-04-30"}).status_code == 200
    assert page(api, tid)["status"] == "leaving"
    assert api.get("/api/alerts").json()["leaving"][0]["date"] == "2026-04-30"
    assert api.patch(url, json={"planned_end": None}).status_code == 200
    assert page(api, tid)["status"] == "housed"


def test_charges_and_discounts(api):
    tid, _ = housed(api)
    charge = {"tenant_id": tid, "month": "2026-03", "amount": 50, "reason": "كهرباء"}
    assert api.post("/api/charges", json=charge).status_code == 200
    assert month(api, tid, "2026-03")["due"] == 750
    assert api.post("/api/charges", json={**charge, "kind": "discount", "amount": 751}).status_code == 400
    assert api.post("/api/charges", json={**charge, "kind": "discount", "amount": 150}).status_code == 200
    assert late(api, "2026-03") == {tid: 600}
    discount = page(api, tid)["charges"][0]
    assert api.post(f"/api/charges/{discount['id']}/void").status_code == 200
    assert late(api, "2026-03") == {tid: 750}
    assert api.post("/api/charges", json={**charge, "month": "2026-02"}).status_code == 400


def move(api, cid, day, rent, **unit):
    return api.post(f"/api/contracts/{cid}/move", json={"date": day, "monthly_rent": rent, **unit})


def test_move_mid_month_keeps_one_account(api):
    tid, cid = housed(api, start="2026-04-01", rent=600, deposit=200)
    pay(api, tid, 600, "2026-04")
    new = move(api, cid, "2026-04-16", 900, bed_id=2).json()["id"]
    row = month(api, tid, "2026-04")
    assert (row["due"], row["paid"], row["remaining"]) == (750, 600, 150)
    assert late(api, "2026-04") == {tid: 150}
    data = page(api, tid)
    assert data["contract"]["unit"] == "شقة 1 · M2" and data["contract"]["deposit"] == 200
    beds = first_room(api)["rooms"][0]["beds"]
    assert [bool(b["contract"]) for b in beds] == [False, True, False, False]

    assert api.post(f"/api/contracts/{new}/cancel").status_code == 200  # تراجع عن النقل
    data = page(api, tid)
    assert data["contract"]["unit"] == "شقة 1 · M1" and data["contract"]["deposit"] == 200
    assert data["balance"] == 0


def test_move_rules(api):
    tid, cid = housed(api)
    housed(api, "سالم", bed=2)
    assert move(api, cid, "2026-04-01", 700, bed_id=2).status_code == 400   # مشغول
    assert move(api, cid, "2026-04-01", 700).status_code == 400             # لا تغيير
    assert move(api, cid, "2026-02-01", 700, bed_id=3).status_code == 400   # قبل العقد
    assert move(api, cid, "2026-05-01", 700, bed_id=3).status_code == 400   # نقل مستقبلي
    assert move(api, cid, "2026-03-01", 750, bed_id=3).status_code == 200   # من أول يوم: تصحيح
    assert [c["id"] for c in page(api, tid)["history"]] == []
    assert month(api, tid, "2026-03")["due"] == 750


def test_rent_increase_keeps_past_months(api):
    tid, cid = housed(api)
    assert move(api, cid, "2026-05-01", 800).status_code == 200
    assert page(api, tid)["status"] == "housed"
    assert first_room(api)["beds_occupied"] == 1
    assert [month(api, tid, m)["due"] for m in ("2026-03", "2026-04", "2026-05")] == [700, 700, 800]


def test_move_from_bed_to_its_whole_room(api):
    tid, cid = housed(api)
    assert move(api, cid, "2026-04-01", 3000, room_id=1).status_code == 200
    apartment = first_room(api)
    assert apartment["beds_occupied"] == 4 and apartment["expected_monthly_income"] == 3000


# ---------- الخروج والتصفية ----------

def test_settlement_refunds_deposit_and_credit(anon, api):
    tid, cid = housed(api, start="2026-04-01", rent=600, deposit=500)
    pay(api, tid, 600, "2026-04")
    pay(api, tid, 600, "2026-05")  # مقدم
    body = {"end_date": "2026-04-10", "damages": 50, "damages_reason": "<مفتاح>"}
    expected = {"deposit": 500, "credit": 1000, "owed": 0, "damages": 50,
                "refund": 1450, "still_owed": 0}
    assert api.post(f"/api/contracts/{cid}/end-preview", json=body).json() == expected
    assert page(api, tid)["status"] == "housed"  # المعاينة لا تحفظ
    assert len(page(api, tid)["payments"]) == 2
    done = api.post(f"/api/contracts/{cid}/end", json=body).json()
    url = done.pop("settlement_url")
    assert done == expected
    assert page(api, tid)["balance"] == 0
    assert all(m["remaining"] == m["overpaid"] == 0 for m in page(api, tid)["months"])
    text = anon.get(url).text
    assert "1,450 درهم" in text and "&lt;مفتاح&gt;" in text
    assert anon.get(url.split("?")[0]).status_code == 404


def test_settlement_uses_deposit_for_oldest_debt(api):
    tid, cid = housed(api, deposit=800)
    done = end(api, cid, "2026-04-15", damages=100, damages_reason="باب").json()
    # عليه 700 + 350 + 100 وله 800
    assert (done["owed"], done["refund"], done["still_owed"]) == (1050, 0, 350)
    assert late(api, "2026-04") == {tid: 350}
    assert month(api, tid, "2026-03")["remaining"] == 0
    assert pay(api, tid, 350, "2026-04").status_code == 200  # يسدد بعد خروجه
    assert late(api, "2026-04") == {}


def test_undo_move_out(anon, api):
    tid, cid = housed(api, deposit=800)
    before = page(api, tid)["balance"]
    url = end(api, cid, "2026-04-15", damages=100).json()["settlement_url"]
    settled = page(api, tid)["payments"][0]["id"]
    assert api.post(f"/api/payments/{settled}/void", json={"reason": "س"}).status_code == 400
    assert api.post(f"/api/contracts/{cid}/reopen").status_code == 200
    data = page(api, tid)
    assert data["balance"] == before and data["contract"]["deposit"] == 800
    assert "تم التراجع" in anon.get(url).text
    assert end(api, cid, "2026-04-15").json()["still_owed"] == 250

    assert contract(api, tenant(api, "سالم"), start="2026-04-16").status_code == 200
    assert api.post(f"/api/contracts/{cid}/reopen").status_code == 400  # السرير أُجّر


def test_returning_tenant(api):
    tid, cid = housed(api)
    pay(api, tid, 700)
    end(api, cid, "2026-03-31")
    assert page(api, tid)["status"] == "left"
    assert contract(api, tid, bed=2, start="2026-03-31").status_code == 400
    assert contract(api, tid, bed=2, start="2026-04-11", rent=600).status_code == 200
    data = page(api, tid)
    assert data["balance"] == 400 and len(data["history"]) == 1


def test_checkin_form(anon, api):
    tid, _ = housed(api, "<b>", deposit=300)
    url = page(api, tid)["contract"]["checkin_url"]
    text = anon.get(url).text
    assert "300 درهم" in text and "&lt;b&gt;" in text
    assert anon.get(url.replace("checkin", "settlement")).status_code == 404


def test_expiring_id_alert(api):
    tid, _ = housed(api)
    api.patch(f"/api/tenants/{tid}", json={"name": "أحمد", "id_expiry": "2026-05-01"})
    alerts = api.get("/api/alerts").json()
    assert alerts["expiring_ids"][0]["tenant_id"] == tid
    assert alerts["late"] == {"count": 1, "total": 1400}


# ---------- الغرفة الكاملة ----------

def rent_room(api, tenant_id, room=1, rent=3000):
    return api.post("/api/contracts", json={
        "tenant_id": tenant_id, "room_id": room, "start_date": "2026-03-01", "monthly_rent": rent})


def first_room(api):
    return api.get("/api/apartments").json()[0]


def test_whole_room_is_one_contract(api):
    first, second = tenant(api), tenant(api, "سالم")
    cid = rent_room(api, first).json()["id"]
    apartment = first_room(api)
    assert apartment["beds_occupied"] == 4
    assert apartment["expected_monthly_income"] == 3000
    assert apartment["rooms"][0]["contract"]["tenant"] == "أحمد"

    assert contract(api, second, bed=1).status_code == 400
    assert rent_room(api, second).status_code == 400
    assert api.patch("/api/beds/1", json={"status": "maintenance"}).status_code == 400

    assert late(api, "2026-03") == {first: 3000}
    receipt = pay(api, first, 3000).json()
    assert "شقة 1 · غرفة ماستر (كاملة)" in api.get(receipt["receipt_url"]).text

    assert api.post(f"/api/contracts/{cid}/end", json={"end_date": "2026-03-31"}).status_code == 200
    apartment = first_room(api)
    assert apartment["beds_occupied"] == 0
    assert {b["status"] for b in apartment["rooms"][0]["beds"]} == {"vacant"}
    assert contract(api, second, bed=1, start="2026-04-01").status_code == 200


def test_room_needs_all_beds_free(api):
    first, second = tenant(api), tenant(api, "سالم")
    contract(api, first, bed=2)
    assert rent_room(api, second).status_code == 400
    api.patch("/api/beds/5", json={"status": "maintenance"})
    assert rent_room(api, second, room=2).status_code == 400
    assert rent_room(api, second, room=999).status_code == 404


def test_contract_is_for_bed_or_room_only(api):
    body = {"tenant_id": tenant(api), "start_date": "2026-03-01", "monthly_rent": 1}
    assert api.post("/api/contracts", json=body).status_code == 422
    assert api.post("/api/contracts", json={**body, "bed_id": 1, "room_id": 1}).status_code == 422


# ---------- كشف الحسابات ----------

def rows(sheet):
    return list(sheet.iter_rows(values_only=True))


def test_accounts_file(anon, api):
    tid, _ = housed(api, "=1+1", start="2026-03-16", rent=620, deposit=200)
    rent_room(api, tenant(api, "سالم"), room=2, rent=2000)
    pay(api, tid, 100)
    voided = pay(api, tid, 5).json()["id"]
    api.post(f"/api/payments/{voided}/void", json={"reason": "خطأ"})
    api.post("/api/charges", json={"tenant_id": tid, "month": "2026-03", "amount": 30, "reason": "ماء"})
    url = "/api/reports/accounts.xlsx?from_month=2026-02&to_month=2026-03"
    assert anon.get(url).status_code == 401
    book = load_workbook(io.BytesIO(api.get(url).content))
    summary, statement, payments, deposits = book.worksheets

    assert rows(statement)[1] == (
        "2026-03", "=1+1", None, "شقة 1 · M1", "ساكن", 620, 320, 30, 350, 100, 250, 0)
    assert statement["B2"].data_type == "s"  # نص وليس معادلة
    assert rows(summary)[1] == ("2026-03", "شقة 1", 2350, 100, 2250, 0)
    assert rows(summary)[-1][2:] == (2350, 100, 2250, 0)
    assert rows(payments)[1][6] == 100 and len(rows(payments)) == 3
    assert rows(deposits)[-1][4:6] == (200, 200)


@pytest.mark.parametrize("first,last", [("2026-03", "2026-02"), ("2020-01", "2026-01")])
def test_accounts_file_bad_range(api, first, last):
    assert api.get(f"/api/reports/accounts.xlsx?from_month={first}&to_month={last}").status_code == 400


# ---------- إدارة الشقق ----------

def codes(api, apartment=0, room=0):
    return [b["code"] for b in api.get("/api/apartments").json()[apartment]["rooms"][room]["beds"]]


def test_build_apartment(api):
    apt = api.post("/api/apartments", json={"name": " شقة 3 "}).json()["id"]
    assert api.post("/api/apartments", json={"name": "شقة 3"}).status_code == 400
    url = f"/api/apartments/{apt}/rooms"
    room = {"name": "غرفة عادية", "room_type": "regular", "count": 3, "bunk": True, "price": 450}
    rid = api.post(url, json=room).json()["id"]
    assert api.post(url, json=room).status_code == 400
    assert api.post(url, json={**room, "name": "غرفة 2", "bunk": False, "count": 2}).status_code == 200
    assert codes(api, 2, 0) == ["R1-سفلي", "R1-علوي", "R2-سفلي"]
    assert codes(api, 2, 1) == ["R3", "R4"]  # الترقيم يكمل داخل الشقة فلا يتكرر رمز
    assert api.post(f"/api/rooms/{rid}/beds", json={"count": 1, "price": 450}).status_code == 200
    assert codes(api, 2, 0)[-1] == "R5"
    assert api.post(url, json={**room, "name": "س", "count": 51}).status_code == 422


def test_edit_places(api):
    tid, _ = housed(api)
    assert api.patch("/api/apartments/1", json={"name": "شقة 2"}).status_code == 400
    assert api.patch("/api/apartments/1", json={"name": "برج النور"}).status_code == 200
    assert api.patch("/api/rooms/1", json={"name": "الصالة"}).status_code == 400
    assert api.patch("/api/rooms/1", json={"name": "ماستر", "bed_price": 900}).status_code == 200
    assert api.patch("/api/beds/1", json={"code": "M2"}).status_code == 400
    assert api.patch("/api/beds/1", json={"code": "A1", "default_price": 950}).status_code == 200
    room = first_room(api)["rooms"][0]
    assert room["name"] == "ماستر"
    assert [b["price"] for b in room["beds"]] == [950, 900, 900, 900]
    assert late(api, "2026-03") == {tid: 700}  # العقد الحالي لا يتغير سعره


def test_delete_keeps_history(api):
    first = tenant(api)
    cid = contract(api, first).json()["id"]
    pay(api, first, 700)
    for url in ("/api/beds/1", "/api/rooms/1", "/api/apartments/1"):
        assert api.delete(url).status_code == 400  # فيها مستأجر
    api.post(f"/api/contracts/{cid}/end", json={"end_date": "2026-03-31"})

    assert api.delete("/api/beds/1").status_code == 200
    assert codes(api) == ["M2", "M3", "M4"]
    assert contract(api, first, bed=1).status_code == 404
    api.post("/api/rooms/1/beds", json={"count": 1, "price": 1})
    assert codes(api)[-1] == "M5"
    whole = api.post("/api/contracts", json={"tenant_id": first, "room_id": 1, "monthly_rent": 1,
                                             "start_date": "2026-04-01"}).json()["id"]
    assert api.delete("/api/beds/2").status_code == 400
    end(api, whole, "2026-04-02")

    assert api.delete("/api/apartments/1").status_code == 200
    assert [a["name"] for a in api.get("/api/apartments").json()] == ["شقة 2"]
    assert contract(api, first, bed=5).status_code == 404
    assert rent_room(api, first, room=1).status_code == 404
    assert api.get("/api/payments").json()[0]["unit"] == "شقة 1 · M1"


def test_room_without_beds_cannot_be_rented(api):
    for bed in range(1, 5):
        assert api.delete(f"/api/beds/{bed}").status_code == 200
    assert rent_room(api, tenant(api)).status_code == 400


# ---------- ترقية القاعدة ----------

def test_migrations_match_models(anon):
    with engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), main.models.Base.metadata) == []
