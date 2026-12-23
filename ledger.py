"""حساب المستأجر: المستحق والمدفوع لكل شهر.

الحساب على مستوى المستأجر لا العقد، لأن النقل أو تغيير الإيجار يفتح عقداً جديداً
في منتصف الشهر بينما الدفعة واحدة. الملغى من العقود والدفعات والرسوم لا يُحسب.
"""
import calendar
from datetime import date

from fastapi import HTTPException
from sqlalchemy.orm import Session, selectinload

import models
from common import is_reserved, month_of, today


# ---------------------- القراءة والقفل ----------------------

def with_history(query):
    contracts = selectinload(models.Tenant.contracts)
    return query.options(
        contracts.selectinload(models.Contract.payments),
        contracts.selectinload(models.Contract.charges),
        contracts.joinedload(models.Contract.bed).joinedload(models.Bed.room)
        .joinedload(models.Room.apartment),
        contracts.joinedload(models.Contract.room).joinedload(models.Room.apartment),
    )


def lock_tenant(db: Session, tenant_id: int) -> models.Tenant:
    """القفل يمنع حركتين متزامنتين على حساب واحد (مثل ضغطتي دفع)."""
    tenant = db.get(models.Tenant, tenant_id, with_for_update=True, populate_existing=True)
    if not tenant or tenant.archived:
        raise HTTPException(404, "المستأجر غير موجود")
    return tenant


# ---------------------- الحساب ----------------------

def live_contracts(tenant: models.Tenant):
    return [c for c in tenant.contracts if c.status != "cancelled"]


def live(items):
    return [item for item in items if item.voided_at is None]


def next_month(month: str) -> str:
    year, number = map(int, month.split("-"))
    return f"{year + number // 12}-{number % 12 + 1:02d}"


def _days(c: models.Contract, month: str) -> tuple[int, int]:
    """(أيام السكن، أيام الشهر) شاملاً يومي الدخول والخروج."""
    year, number = map(int, month.split("-"))
    in_month = calendar.monthrange(year, number)[1]
    first = max(c.start_date, date(year, number, 1))
    last = min(c.end_date or date.max, date(year, number, in_month))
    return max((last - first).days + 1, 0), in_month


def rent_due(contracts, month: str) -> float:
    """الشهر الكامل بإيجاره كما هو، والجزئي بعدد الأيام مقرّباً لأقرب درهم."""
    total, partial = 0.0, False
    for c in contracts:
        days, in_month = _days(c, month)
        if days:
            total += c.monthly_rent * days / in_month
            partial = partial or days < in_month
    return round(total) if partial else round(total, 2)


def month_row(tenant: models.Tenant, month: str, contracts=None) -> dict:
    contracts = live_contracts(tenant) if contracts is None else contracts
    rent = rent_due(contracts, month)
    charges = sum(x.amount for c in contracts for x in live(c.charges) if x.month == month)
    paid = sum(p.amount for c in contracts for p in live(c.payments) if p.month == month)
    due = round(rent + charges, 2)
    return {"month": month, "rent": rent, "charges": round(charges, 2), "due": due,
            "paid": round(paid, 2), "remaining": max(round(due - paid, 2), 0),
            "overpaid": max(round(paid - due, 2), 0)}


def tenant_months(tenant: models.Tenant, through: str | None = None, contracts=None) -> list[dict]:
    """كل شهر فيه حركة حتى الشهر المطلوب، مع أي أشهر لاحقة دُفعت مقدماً."""
    contracts = live_contracts(tenant) if contracts is None else contracts
    if not contracts:
        return []
    recorded = [x.month for c in contracts for x in live(c.payments) + live(c.charges)]
    month = min([month_of(c.start_date) for c in contracts] + recorded)
    last = max([through or month_of(today())] + recorded)
    rows = []
    while month <= last:
        row = month_row(tenant, month, contracts)
        if row["due"] or row["paid"] or row["charges"]:
            rows.append(row)
        month = next_month(month)
    return rows


def balance(tenant: models.Tenant, through: str | None = None) -> float:
    """موجب: عليه. سالب: له. لا يدخل فيه المدفوع مقدماً ولا حجز لم يحن موعده."""
    arrived = [c for c in live_contracts(tenant) if not is_reserved(c)]
    through = through or month_of(today())
    return round(sum(r["due"] - r["paid"] for r in tenant_months(tenant, through, arrived)
                     if r["month"] <= through), 2)


def contract_for(tenant: models.Tenant, month: str) -> models.Contract | None:
    """العقد الذي تُسجَّل عليه حركة الشهر: آخر عقد بدأ فيه أو قبله."""
    contracts = sorted(live_contracts(tenant), key=lambda c: (c.start_date, c.id))
    started = [c for c in contracts if month_of(c.start_date) <= month]
    return started[-1] if started else next(iter(contracts), None)
