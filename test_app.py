import io
import os
import tempfile

os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp()}/test.db"
os.environ["ADMIN_PASSWORD"] = "كلمة-اختبار"

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import MetaData

import main
import security
from database import engine, migrate


def drop_everything():
    metadata = MetaData()
    metadata.reflect(engine)
    metadata.drop_all(engine)


@pytest.fixture
def anon():
    drop_everything()
    migrate()
    main.seed_if_empty()
    security._failed_logins.clear()
    return TestClient(main.app)


@pytest.fixture
def api(anon):
    token = anon.post("/api/login", json={"password": "كلمة-اختبار"}).json()["token"]
    return TestClient(main.app, headers={"Authorization": f"Bearer {token}"})


def tenant(api, name="أحمد"):
    return api.post("/api/tenants", json={"name": name}).json()["id"]


def contract(api, tenant_id, bed=1, start="2026-03-01", rent=700):
    return api.post("/api/contracts", json={
        "tenant_id": tenant_id, "bed_id": bed, "start_date": start, "monthly_rent": rent})


def pay(api, cid, amount, month="2026-03", **extra):
    return api.post("/api/payments", json={
        "contract_id": cid, "month": month, "amount": amount, **extra})


def late(api, month):
    return {x["contract_id"]: x["remaining"] for x in api.get(f"/api/late?month={month}").json()}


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
    cid = contract(api, tenant(api, "<img src=x>")).json()["id"]
    first = pay(api, cid, 100.5).json()
    second = pay(api, cid, 50).json()
    assert anon.get(f"/receipt/{first['id']}").status_code == 404
    signature = first["receipt_url"].split("?")[1]
    assert anon.get(f"/receipt/{second['id']}?{signature}").status_code == 404
    page = anon.get(first["receipt_url"])
    assert page.status_code == 200
    assert "<img src=x>" not in page.text and "&lt;img src=x&gt;" in page.text
    assert "100.50 درهم" in page.text


# ---------- الحسابات ----------

def test_partial_payments(api):
    cid = contract(api, tenant(api)).json()["id"]
    assert late(api, "2026-03") == {cid: 700}
    assert pay(api, cid, 100).status_code == 200
    assert late(api, "2026-03") == {cid: 600}
    assert pay(api, cid, 600.01).status_code == 400
    assert pay(api, cid, 600).status_code == 200
    assert late(api, "2026-03") == {}
    assert pay(api, cid, 1).status_code == 400
    assert api.get("/api/summary?month=2026-03").json()["total_collected"] == 700


def test_not_late_before_move_in(api):
    cid = contract(api, tenant(api)).json()["id"]
    assert late(api, "2026-02") == {}
    assert pay(api, cid, 700, "2026-02").status_code == 400


def test_debt_survives_move_out_and_can_be_paid(api):
    cid = contract(api, tenant(api)).json()["id"]
    assert api.post(f"/api/contracts/{cid}/end", json={"end_date": "2026-04-05"}).status_code == 200
    assert late(api, "2026-04") == {cid: 117}  # 700 × 5 ÷ 30
    assert late(api, "2026-05") == {}
    assert pay(api, cid, 700, "2026-05").status_code == 400
    assert pay(api, cid, 117, "2026-04").status_code == 200
    assert late(api, "2026-04") == {}


@pytest.mark.parametrize("start,end,month,due", [
    ("2026-04-25", None, "2026-04", 100),           # 6 أيام من 30
    ("2026-04-25", None, "2026-05", 500),           # شهر كامل
    ("2026-04-30", None, "2026-04", 17),            # يوم واحد
    ("2026-01-01", "2026-04-15", "2026-04", 250),
    ("2026-01-01", "2026-04-30", "2026-04", 500),   # خرج آخر يوم
    ("2026-04-10", "2026-04-12", "2026-04", 50),    # دخل وخرج في نفس الشهر
    ("2028-02-15", None, "2028-02", 259),           # سنة كبيسة: 15 من 29
    ("2026-04-25", None, "2026-03", 0),
    ("2026-01-01", "2026-04-15", "2026-05", 0),
])
def test_prorated_by_days(api, start, end, month, due):
    cid = contract(api, tenant(api), start=start, rent=500).json()["id"]
    if end:
        api.post(f"/api/contracts/{cid}/end", json={"end_date": end})
    assert api.get(f"/api/contracts/{cid}/balance?month={month}").json()["due"] == due


def test_move_out_reports_overpayment(api):
    cid = contract(api, tenant(api), start="2026-04-01", rent=600).json()["id"]
    assert pay(api, cid, 600, "2026-04").status_code == 200
    settlement = api.post(f"/api/contracts/{cid}/end", json={"end_date": "2026-04-10"}).json()
    assert settlement == {"due": 200, "paid": 600, "remaining": 0, "overpaid": 400}
    assert late(api, "2026-04") == {}


# ---------- المدخلات ----------

@pytest.mark.parametrize("amount,month,extra", [
    (-5, "2026-03", {}), (0, "2026-03", {}), (5, "abc", {}), (5, "2026-13", {}),
    (5, "2026-03", {"method": "<b>"}),
])
def test_invalid_payment(api, amount, month, extra):
    cid = contract(api, tenant(api)).json()["id"]
    response = pay(api, cid, amount, month, **extra)
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], str)


def test_contract_rules(api):
    first, second = tenant(api), tenant(api, "سالم")
    cid = contract(api, first).json()["id"]
    assert contract(api, first, bed=2).status_code == 400
    assert contract(api, second, bed=1).status_code == 400
    assert api.patch("/api/beds/1", json={"status": "vacant"}).status_code == 400
    assert api.patch("/api/beds/2", json={"status": "maintenance"}).status_code == 200
    assert contract(api, second, bed=2).status_code == 400
    assert api.post(f"/api/contracts/{cid}/end", json={"end_date": "2026-02-28"}).status_code == 400
    assert api.post("/api/tenants", json={"name": "  "}).status_code == 422


def test_login_limit_uses_cloudflare_ip_on_render(anon, monkeypatch):
    def attempt(ip, password="خطأ"):
        return anon.post("/api/login", json={"password": password},
                         headers={"CF-Connecting-IP": ip}).status_code

    monkeypatch.setenv("RENDER", "true")
    for _ in range(security.MAX_FAILED_LOGINS):
        attempt("1.1.1.1")
    assert attempt("1.1.1.1", "كلمة-اختبار") == 429
    assert attempt("2.2.2.2", "كلمة-اختبار") == 200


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

    assert late(api, "2026-03") == {cid: 3000}
    receipt = pay(api, cid, 3000).json()
    assert "شقة 1 · غرفة ماستر (كاملة)" in api.get(receipt["receipt_url"]).text

    assert api.post(f"/api/contracts/{cid}/end", json={"end_date": "2026-03-31"}).status_code == 200
    apartment = first_room(api)
    assert apartment["beds_occupied"] == 0
    assert {b["status"] for b in apartment["rooms"][0]["beds"]} == {"vacant"}
    assert contract(api, second, bed=1).status_code == 200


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
    cid = contract(api, tenant(api, "=1+1"), start="2026-03-16", rent=620).json()["id"]
    rent_room(api, tenant(api, "سالم"), room=2, rent=2000)
    pay(api, cid, 100)
    url = "/api/reports/accounts.xlsx?from_month=2026-02&to_month=2026-03"
    assert anon.get(url).status_code == 401
    book = load_workbook(io.BytesIO(api.get(url).content))
    summary, statement, payments = book.worksheets

    assert rows(statement)[1] == (
        "2026-03", "=1+1", None, "شقة 1 · M1", "نشط", 620, 320, 100, 220, 0)
    assert statement["B2"].data_type == "s"  # نص وليس معادلة
    assert rows(summary)[1] == ("2026-03", "شقة 1", 2320, 100, 2220, 0)
    assert rows(summary)[-1][2:] == (2320, 100, 2220, 0)
    assert rows(payments)[1][-1] == 100 and len(rows(payments)) == 3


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
    cid = contract(api, tenant(api), rent=700).json()["id"]
    assert api.patch("/api/apartments/1", json={"name": "شقة 2"}).status_code == 400
    assert api.patch("/api/apartments/1", json={"name": "برج النور"}).status_code == 200
    assert api.patch("/api/rooms/1", json={"name": "الصالة"}).status_code == 400
    assert api.patch("/api/rooms/1", json={"name": "ماستر", "bed_price": 900}).status_code == 200
    assert api.patch("/api/beds/1", json={"code": "M2"}).status_code == 400
    assert api.patch("/api/beds/1", json={"code": "A1", "default_price": 950}).status_code == 200
    room = first_room(api)["rooms"][0]
    assert room["name"] == "ماستر"
    assert [b["price"] for b in room["beds"]] == [950, 900, 900, 900]
    assert late(api, "2026-03") == {cid: 700}  # العقد الحالي لا يتغير سعره


def test_delete_keeps_history(api):
    first = tenant(api)
    cid = contract(api, first).json()["id"]
    pay(api, cid, 700)
    for url in ("/api/beds/1", "/api/rooms/1", "/api/apartments/1"):
        assert api.delete(url).status_code == 400  # فيها مستأجر
    api.post(f"/api/contracts/{cid}/end", json={"end_date": "2026-03-31"})

    assert api.delete("/api/beds/1").status_code == 200
    assert codes(api) == ["M2", "M3", "M4"]
    assert contract(api, first, bed=1).status_code == 404
    api.post("/api/rooms/1/beds", json={"count": 1, "price": 1})
    assert codes(api)[-1] == "M5"
    whole = rent_room(api, first).json()["id"]
    assert api.delete("/api/beds/2").status_code == 400
    api.post(f"/api/contracts/{whole}/end", json={"end_date": "2026-03-31"})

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
