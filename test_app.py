import os
import tempfile

os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp()}/test.db"
os.environ["ADMIN_PASSWORD"] = "كلمة-اختبار"

import pytest
from fastapi.testclient import TestClient

import main
import security
from database import Base, engine


@pytest.fixture
def anon():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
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
