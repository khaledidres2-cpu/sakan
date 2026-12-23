"""الدفعات والرسوم والمتأخرون وكشف الحسابات."""
from datetime import date, datetime, time
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, StringConstraints
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

import ledger
import models
import reports
import security
from common import (
    MONTH_PATTERN, Money, Month, MonthQuery, Reason, active_contract, is_reserved, local_time,
    log_action, money, month_of, require_auth, today,
)
from database import get_db

router = APIRouter()

METHOD_NAMES = {"cash": "نقدي", "transfer": "تحويل", "other": "أخرى", "settlement": "تصفية خروج"}


def next_receipt_no(db: Session) -> str:
    year = local_time(datetime.utcnow()).year
    count = db.query(models.Payment).filter(
        models.Payment.receipt_no.like(f"SKN-{year}-%")).count()
    return f"SKN-{year}-{count + 1:04d}"


def commit_or_retry(db: Session):
    try:
        db.commit()
    except IntegrityError:  # دفعة أخرى أخذت رقم الإيصال نفسه في نفس اللحظة
        db.rollback()
        raise HTTPException(409, "لم تُحفظ العملية، حاول مرة أخرى")


def add_payment(db: Session, tenant: models.Tenant, month: str, amount: float, method: str,
                notes: str = "", paid_at: datetime | None = None,
                settlement_id: int | None = None) -> models.Payment:
    p = models.Payment(receipt_no=next_receipt_no(db), month=month, amount=amount, method=method,
                       notes=notes, paid_at=paid_at or datetime.utcnow(),
                       settlement_id=settlement_id)
    ledger.contract_for(tenant, month).payments.append(p)
    try:
        db.flush()  # الرقم التالي يُحسب من المحفوظ
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "لم تُحفظ العملية، حاول مرة أخرى")
    return p


class PaymentBody(BaseModel):
    tenant_id: int
    month: Month
    amount: Money
    method: Literal["cash", "transfer", "other"] = "cash"
    paid_on: Optional[date] = None  # لتسجيل دفعة سابقة
    notes: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] = ""


@router.post("/api/payments")
def create_payment(body: PaymentBody, db: Session = Depends(get_db), _=Depends(require_auth)):
    t = ledger.lock_tenant(db, body.tenant_id)
    row = ledger.month_row(t, body.month)
    if not row["due"]:
        raise HTTPException(400, f"لا يوجد مستحق على {t.name} في شهر {body.month}")
    if not row["remaining"]:
        raise HTTPException(400, f"شهر {body.month} مدفوع بالكامل")
    if body.amount > row["remaining"]:
        raise HTTPException(
            400, f"المبلغ أكبر من المتبقي لشهر {body.month}: {money(row['remaining'])} درهم")
    paid_at = None
    if body.paid_on and body.paid_on != today():
        if body.paid_on > today() or body.paid_on.year < 2015:
            raise HTTPException(400, "تاريخ الدفع غير صحيح")
        paid_at = datetime.combine(body.paid_on, time(8))  # ظهراً بتوقيت الإمارات
    p = add_payment(db, t, body.month, body.amount, body.method, body.notes, paid_at)
    log_action(db, f"استلام {money(p.amount)} درهم من {t.name} عن شهر {p.month} — إيصال {p.receipt_no}")
    commit_or_retry(db)
    return {"id": p.id, "receipt_no": p.receipt_no, "receipt_url": security.receipt_url(p.id)}


class VoidBody(BaseModel):
    reason: Reason


@router.post("/api/payments/{payment_id}/void")
def void_payment(payment_id: int, body: VoidBody,
                 db: Session = Depends(get_db), _=Depends(require_auth)):
    p = db.get(models.Payment, payment_id)
    if not p:
        raise HTTPException(404, "الدفعة غير موجودة")
    t = ledger.lock_tenant(db, p.contract.tenant_id)
    db.refresh(p)
    if p.voided_at:
        raise HTTPException(400, "الدفعة ملغاة من قبل")
    if p.settlement_id:
        raise HTTPException(400, "هذا قيد من تصفية الخروج، تراجع عن الإخلاء بدلاً منه")
    if any(ledger.live(c.settlements) for c in t.contracts if c.id >= p.contract_id):
        raise HTTPException(400, "الحساب مُصفّى بعد هذه الدفعة، تراجع عن الإخلاء أولاً")
    p.voided_at, p.void_reason = datetime.utcnow(), body.reason
    log_action(db, f"إلغاء إيصال {p.receipt_no} بمبلغ {money(p.amount)} درهم من {t.name}: {body.reason}")
    db.commit()
    return {"ok": True}


# ---------------------- الرسوم والخصومات ----------------------

class ChargeBody(BaseModel):
    tenant_id: int
    kind: Literal["fee", "discount"] = "fee"
    month: Month
    amount: Money
    reason: Reason


@router.post("/api/charges")
def create_charge(body: ChargeBody, db: Session = Depends(get_db), _=Depends(require_auth)):
    t = ledger.lock_tenant(db, body.tenant_id)
    c = ledger.contract_for(t, body.month)
    if not c or body.month < month_of(c.start_date):
        raise HTTPException(400, f"{t.name} لم يكن ساكناً في شهر {body.month}")
    row = ledger.month_row(t, body.month)
    if body.kind == "discount" and body.amount > row["remaining"]:
        raise HTTPException(
            400, f"الخصم أكبر من المتبقي لشهر {body.month}: {money(row['remaining'])} درهم")
    c.charges.append(models.Charge(
        month=body.month, reason=body.reason,
        amount=body.amount if body.kind == "fee" else -body.amount))
    name = "رسوم على" if body.kind == "fee" else "خصم لـ"
    log_action(db, f"{name} {t.name}: {money(body.amount)} درهم عن {body.month} ({body.reason})")
    db.commit()
    return {"ok": True}


@router.post("/api/charges/{charge_id}/void")
def void_charge(charge_id: int, db: Session = Depends(get_db), _=Depends(require_auth)):
    x = db.get(models.Charge, charge_id)
    if not x or x.voided_at:
        raise HTTPException(404, "الرسوم غير موجودة")
    t = ledger.lock_tenant(db, x.contract.tenant_id)
    if any(ledger.live(c.settlements) for c in t.contracts if c.id >= x.contract_id):
        raise HTTPException(400, "الحساب مُصفّى، تراجع عن الإخلاء أولاً")
    x.voided_at = datetime.utcnow()
    log_action(db, f"إلغاء رسوم أو خصم {t.name}: {money(abs(x.amount))} درهم ({x.reason})")
    db.commit()
    return {"ok": True}


# ---------------------- القوائم ----------------------

@router.get("/api/payments")
def list_payments(month: Annotated[Optional[str], Query(pattern=MONTH_PATTERN)] = None,
                  db: Session = Depends(get_db), _=Depends(require_auth)):
    contract = joinedload(models.Payment.contract)
    q = db.query(models.Payment).options(
        contract.joinedload(models.Contract.tenant), contract.joinedload(models.Contract.bed),
        contract.joinedload(models.Contract.room)).order_by(models.Payment.paid_at.desc())
    if month:
        q = q.filter(models.Payment.month == month)
    return [{
        "id": p.id, "receipt_no": p.receipt_no, "month": p.month,
        "amount": p.amount, "method": p.method, "voided": p.voided_at is not None,
        "paid_at": p.paid_at.isoformat(), "tenant_id": p.contract.tenant_id,
        "tenant": p.contract.tenant.name, "unit": p.contract.unit,
        "receipt_url": security.receipt_url(p.id),
    } for p in q.all()]


def all_tenants(db: Session):
    """يشمل المحذوفين: حركتهم السابقة تبقى في الكشوف."""
    return ledger.with_history(db.query(models.Tenant)).order_by(models.Tenant.name).all()


@router.get("/api/late")
def late_report(month: MonthQuery, db: Session = Depends(get_db), _=Depends(require_auth)):
    """كل من عليه مبلغ حتى نهاية الشهر المختار، ومنهم المغادرون، الأكبر ديناً أولاً."""
    out = []
    for t in all_tenants(db):
        owed = ledger.balance(t, month)
        if owed > 0:
            c = ledger.contract_for(t, month)
            months = [r["month"] for r in ledger.tenant_months(t, month)
                      if r["remaining"] and r["month"] <= month]
            out.append({"tenant_id": t.id, "tenant": t.name, "phone": t.phone or "",
                        "unit": c.unit, "owed": owed, "months": months,
                        "left": active_contract(t) is None})
    return sorted(out, key=lambda x: -x["owed"])


@router.get("/api/summary")
def month_summary(month: MonthQuery, db: Session = Depends(get_db), _=Depends(require_auth)):
    payments = db.query(models.Payment).filter_by(month=month, voided_at=None).all()
    active = db.query(models.Contract).filter_by(status="active").all()
    return {
        "month": month,
        "total_collected": round(sum(p.amount for p in payments), 2),
        "payments_count": len(payments),
        "active_contracts": sum(not is_reserved(c) for c in active),
    }


# ---------------------- كشف الحسابات ----------------------

def months_between(first: str, last: str) -> list[str]:
    start, end = (int(m[:4]) * 12 + int(m[5:]) - 1 for m in (first, last))
    if not 0 <= end - start < 24:
        raise HTTPException(400, "اختر فترة صحيحة لا تتجاوز 24 شهراً")
    return [f"{n // 12}-{n % 12 + 1:02d}" for n in range(start, end + 1)]


@router.get("/api/reports/accounts.xlsx")
def accounts_report(from_month: MonthQuery, to_month: MonthQuery,
                    db: Session = Depends(get_db), _=Depends(require_auth)):
    months = months_between(from_month, to_month)
    tenants = all_tenants(db)
    statement, payments, deposits = [], [], []
    for month in months:
        for t in tenants:
            row = ledger.month_row(t, month)
            if row["due"] or row["paid"]:
                c = ledger.contract_for(t, month)
                statement.append({
                    **row, "apartment": c.apartment.name, "tenant": t.name, "phone": t.phone,
                    "unit": c.unit, "status": "ساكن" if active_contract(t) else "غادر",
                    "rent": c.monthly_rent, "rent_due": row["rent"]})
    for t in tenants:
        for c in ledger.live_contracts(t):
            payments += [{
                "receipt_no": p.receipt_no, "paid_at": local_time(p.paid_at), "month": p.month,
                "tenant": t.name, "unit": c.unit, "method": METHOD_NAMES.get(p.method, p.method),
                "amount": p.amount, "notes": p.notes,
            } for p in ledger.live(c.payments) if p.month in months]
            settlement = next(iter(ledger.live(c.settlements)), None)
            if c.deposit or settlement:
                deposits.append({
                    "tenant": t.name, "unit": c.unit, "start": str(c.start_date),
                    "end": str(c.end_date or ""), "deposit": c.deposit or 0,
                    "held": (c.deposit or 0) if c.status == "active" else 0,
                    "damages": settlement.damages if settlement else 0,
                    "refund": settlement.refund if settlement else 0})
    payments.sort(key=lambda p: p["paid_at"])

    return Response(
        reports.build_accounts_workbook(statement, payments, deposits),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition":
                 f'attachment; filename="sakan-{from_month}_{to_month}.xlsx"'})
