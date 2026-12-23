"""رحلة المستأجر: تسجيل، حجز أو تسكين، تصحيح، نقل، إشعار خروج، إخلاء وتصفية، وتراجع."""
from datetime import date, datetime, timedelta
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import AfterValidator, BaseModel, StringConstraints, model_validator
from sqlalchemy.orm import Session

import ledger
import models
import security
from common import (
    Money, MoneyOrZero, MonthQuery, active_contract, is_reserved, log_action, money, month_of,
    require_auth, today, visible,
)
from database import get_db
from payments import add_payment
from places import get_bed, get_room

router = APIRouter()

SETTLEMENT = "settlement"  # طريقة دفع القيود التي تنشئها التصفية


def _sane(day: date) -> date:
    if not date(2015, 1, 1) <= day <= today() + timedelta(days=366):
        raise ValueError("تاريخ غير منطقي")
    return day


Day = Annotated[date, AfterValidator(_sane)]


# ---------------------- قراءة ----------------------

def tenant_status(tenant: models.Tenant) -> str:
    current = active_contract(tenant)
    if current:
        if is_reserved(current):
            return "reserved"
        return "leaving" if current.planned_end else "housed"
    return "left" if ledger.live_contracts(tenant) else "new"


def person(t: models.Tenant) -> dict:
    return {"id": t.id, "name": t.name, "phone": t.phone or "", "id_number": t.id_number or "",
            "nationality": t.nationality or "", "id_expiry": t.id_expiry,
            "emergency_contact": t.emergency_contact or "", "notes": t.notes or ""}


@router.get("/api/tenants")
def list_tenants(db: Session = Depends(get_db), _=Depends(require_auth)):
    out = []
    for t in ledger.with_history(db.query(models.Tenant)).filter_by(archived=False).order_by(
            models.Tenant.name).all():
        current = active_contract(t)
        out.append({**person(t), "status": tenant_status(t), "balance": ledger.balance(t),
                    "unit": current.unit if current else None})
    return out


def contract_out(c: models.Contract) -> dict:
    settlement = next(iter(ledger.live(c.settlements)), None)
    return {
        "id": c.id, "unit": c.unit, "bed_id": c.bed_id, "room_id": c.room_id,
        "start_date": c.start_date, "end_date": c.end_date, "planned_end": c.planned_end,
        "monthly_rent": c.monthly_rent, "deposit": c.deposit or 0, "status": c.status,
        "reserved": is_reserved(c), "previous_id": c.previous_id, "notes": c.notes or "",
        "checkin_url": security.document_url("checkin", c.id),
        "settlement_url": security.document_url("settlement", settlement.id) if settlement else None,
    }


@router.get("/api/tenants/{tenant_id}")
def tenant_page(tenant_id: int, db: Session = Depends(get_db), _=Depends(require_auth)):
    t = ledger.with_history(db.query(models.Tenant)).filter_by(id=tenant_id, archived=False).first()
    if not t:
        raise HTTPException(404, "المستأجر غير موجود")
    current = active_contract(t)
    contracts = list(reversed(t.contracts))
    return {
        **person(t), "status": tenant_status(t), "balance": ledger.balance(t),
        "months": list(reversed(ledger.tenant_months(t))),
        "contract": contract_out(current) if current else None,
        "history": [contract_out(c) for c in contracts if c is not current],
        "payments": [{
            "id": p.id, "receipt_no": p.receipt_no, "month": p.month, "amount": p.amount,
            "method": p.method, "paid_at": p.paid_at.isoformat(), "notes": p.notes or "",
            "voided": p.voided_at is not None, "void_reason": p.void_reason or "",
            "receipt_url": security.receipt_url(p.id),
        } for p in sorted((p for c in contracts for p in c.payments),
                          key=lambda p: p.id, reverse=True)],
        "charges": [{
            "id": x.id, "month": x.month, "amount": x.amount, "reason": x.reason,
            "voided": x.voided_at is not None, "from_settlement": x.settlement_id is not None,
        } for x in sorted((x for c in contracts for x in c.charges),
                          key=lambda x: x.id, reverse=True)],
    }


@router.get("/api/tenants/{tenant_id}/month")
def tenant_month(tenant_id: int, month: MonthQuery,
                 db: Session = Depends(get_db), _=Depends(require_auth)):
    t = db.get(models.Tenant, tenant_id)
    if not t:
        raise HTTPException(404, "المستأجر غير موجود")
    return ledger.month_row(t, month)


# ---------------------- بيانات المستأجر ----------------------

def text(limit: int):
    return Annotated[str, StringConstraints(strip_whitespace=True, max_length=limit)]


class TenantBody(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
    phone: text(30) = ""
    id_number: text(50) = ""
    nationality: text(60) = ""
    id_expiry: Optional[date] = None
    emergency_contact: text(150) = ""
    notes: text(2000) = ""


def require_new_id_number(db: Session, id_number: str, current_id: int | None = None):
    if not id_number:
        return
    other = db.query(models.Tenant).filter_by(id_number=id_number, archived=False).filter(
        models.Tenant.id != (current_id or 0)).first()
    if other:
        raise HTTPException(400, f"رقم الهوية مسجل باسم {other.name}، افتح ملفه بدل تسجيله مرة ثانية")


def add_tenant(db: Session, body: TenantBody) -> models.Tenant:
    require_new_id_number(db, body.id_number)
    t = models.Tenant(**body.model_dump())
    db.add(t)
    db.flush()
    log_action(db, f"تسجيل مستأجر جديد: {t.name}")
    return t


@router.post("/api/tenants")
def create_tenant(body: TenantBody, db: Session = Depends(get_db), _=Depends(require_auth)):
    t = add_tenant(db, body)
    db.commit()
    return {"id": t.id}


@router.patch("/api/tenants/{tenant_id}")
def update_tenant(tenant_id: int, body: TenantBody,
                  db: Session = Depends(get_db), _=Depends(require_auth)):
    t = ledger.lock_tenant(db, tenant_id)
    require_new_id_number(db, body.id_number, t.id)
    old_name = t.name
    for key, value in body.model_dump(exclude_unset=True).items():
        setattr(t, key, value)
    renamed = f" (كان {old_name})" if old_name != t.name else ""
    log_action(db, f"تعديل بيانات {t.name}{renamed}")
    db.commit()
    return {"id": t.id}


@router.delete("/api/tenants/{tenant_id}")
def delete_tenant(tenant_id: int, db: Session = Depends(get_db), _=Depends(require_auth)):
    t = ledger.lock_tenant(db, tenant_id)
    if active_contract(t):
        raise HTTPException(400, f"{t.name} له سكن أو حجز قائم، أخلِه أو ألغِ الحجز أولاً")
    owed = ledger.balance(t)
    if owed:
        side = "عليه" if owed > 0 else "له"
        raise HTTPException(400, f"الحساب غير مصفّى: {side} {money(abs(owed))} درهم")
    t.archived = True
    log_action(db, f"حذف المستأجر {t.name}")
    db.commit()
    return {"ok": True}


# ---------------------- السكن ----------------------

class UnitBody(BaseModel):
    bed_id: Optional[int] = None
    room_id: Optional[int] = None  # الغرفة كاملة بعقد واحد


def find_unit(db: Session, body: UnitBody) -> tuple[models.Room, list[models.Bed]]:
    """يعيد الغرفة مقفلة وسرايرها المطلوبة."""
    bed = get_bed(db, body.bed_id) if body.bed_id is not None else None
    room = bed.room if bed else get_room(db, body.room_id)
    if room.apartment.archived:
        raise HTTPException(404, "الشقة غير موجودة")
    beds = [bed] if bed else visible(room.beds)
    if not beds:
        raise HTTPException(400, f"أضف سريراً إلى {room.name} أولاً")
    return room, beds


def require_free(room, beds, start: date, exclude=()):
    """المكان شاغر الآن، ولم يسكنه أحد في تاريخ الدخول أو بعده."""
    def others(owner):
        return [c for c in owner.contracts if c.status != "cancelled" and c not in exclude]

    if any(c.status == "active" for c in others(room)):
        raise HTTPException(400, f"{room.name} مؤجرة كاملة أو محجوزة")
    for bed in beds:
        if any(c.status == "active" for c in others(bed)):
            raise HTTPException(400, f"السرير {bed.code} مؤجّر أو محجوز")
        if bed.status == "maintenance":
            raise HTTPException(400, f"السرير {bed.code} تحت الصيانة")
    for c in others(room) + [c for bed in beds for c in others(bed)]:
        if c.end_date and c.end_date > start:
            raise HTTPException(400, f"{c.tenant.name} كان في هذا المكان حتى {c.end_date}")


def set_beds(c: models.Contract, status: str):
    for bed in (visible(c.room.beds) if c.room else [c.bed]):
        bed.status = status


def require_after_last_stay(tenant: models.Tenant, start: date, exclude=()):
    """لا تتداخل فترتان لنفس المستأجر فيُحسب اليوم مرتين."""
    for c in ledger.live_contracts(tenant):
        if c not in exclude and c.end_date and start <= c.end_date:
            raise HTTPException(400, f"{tenant.name} كان ساكناً حتى {c.end_date}، اختر تاريخاً بعده")


class ContractBody(UnitBody):
    tenant_id: Optional[int] = None
    new_tenant: Optional[TenantBody] = None  # التسجيل والتسكين معاً أو لا شيء
    start_date: Day
    monthly_rent: Money
    deposit: MoneyOrZero = 0
    planned_end: Optional[Day] = None
    notes: text(2000) = ""

    @model_validator(mode="after")
    def one_of_each(self):
        if (self.bed_id is None) == (self.room_id is None):
            raise ValueError("اختر سريراً أو غرفة")
        if (self.tenant_id is None) == (self.new_tenant is None):
            raise ValueError("اختر مستأجراً أو سجّل جديداً")
        return self


def require_end_after_start(end: date | None, start: date):
    if end and end < start:
        raise HTTPException(400, f"تاريخ الخروج قبل تاريخ الدخول ({start})")


@router.post("/api/contracts")
def create_contract(body: ContractBody, db: Session = Depends(get_db), _=Depends(require_auth)):
    tenant = add_tenant(db, body.new_tenant) if body.new_tenant else ledger.lock_tenant(db, body.tenant_id)
    current = active_contract(tenant)
    if current:
        raise HTTPException(400, f"{tenant.name} له سكن أو حجز في {current.unit}")
    room, beds = find_unit(db, body)
    require_free(room, beds, body.start_date)
    require_after_last_stay(tenant, body.start_date)
    require_end_after_start(body.planned_end, body.start_date)

    c = models.Contract(tenant=tenant, **body.model_dump(exclude={"tenant_id", "new_tenant"}))
    for bed in beds:
        bed.status = "occupied"
    db.add(c)
    db.flush()
    verb = "حجز" if is_reserved(c) else "تسكين"
    log_action(db, f"{verb} {tenant.name} في {c.unit} من {c.start_date} بإيجار {money(c.monthly_rent)} درهم")
    db.commit()
    return {"id": c.id, "tenant_id": tenant.id}


def lock_contract(db: Session, contract_id: int, status: str = "active") -> models.Contract:
    c = db.get(models.Contract, contract_id)
    if not c:
        raise HTTPException(404, "العقد غير موجود")
    ledger.lock_tenant(db, c.tenant_id)
    db.refresh(c)
    if c.status != status:
        raise HTTPException(400, "تغيّرت حالة العقد، حدّث الصفحة")
    return c


class ContractUpdate(BaseModel):
    """تصحيح خطأ في الإدخال: يسري على العقد من بدايته."""
    start_date: Optional[Day] = None
    monthly_rent: Optional[Money] = None
    deposit: Optional[MoneyOrZero] = None
    planned_end: Optional[Day] = None  # null يلغي إشعار الخروج
    notes: Optional[text(2000)] = None


@router.patch("/api/contracts/{contract_id}")
def correct_contract(contract_id: int, body: ContractUpdate,
                     db: Session = Depends(get_db), _=Depends(require_auth)):
    c = lock_contract(db, contract_id)
    changes = {k: v for k, v in body.model_dump(exclude_unset=True).items()
               if v is not None or k == "planned_end"}
    start = changes.get("start_date", c.start_date)
    if start != c.start_date:
        if c.previous_id:
            raise HTTPException(400, "تاريخ هذا العقد مرتبط بالنقل، تراجع عن النقل ثم أعده بالتاريخ الصحيح")
        require_after_last_stay(c.tenant, start, exclude=[c])
        room, beds = find_unit(db, UnitBody(bed_id=c.bed_id, room_id=c.room_id))
        require_free(room, beds, start, exclude=[c])
    require_end_after_start(changes.get("planned_end", c.planned_end), start)

    labels = {"start_date": "الدخول", "monthly_rent": "الإيجار", "deposit": "التأمين",
              "planned_end": "الخروج المتوقع", "notes": "الملاحظات"}
    changed = []
    for key, value in changes.items():
        old = getattr(c, key)
        if old != value:
            changed.append(labels[key] if key == "notes" else
                           f"{labels[key]} من {old if old is not None else '—'} إلى {value if value is not None else '—'}")
            setattr(c, key, value)
    if changed:
        log_action(db, f"تعديل عقد {c.tenant.name}: {'، '.join(changed)}")
    db.commit()
    return {"ok": True}


class MoveBody(UnitBody):
    """نقل لمكان آخر أو تغيير الإيجار من تاريخ؛ ما قبله يبقى بحسابه القديم."""
    date: Day
    monthly_rent: Money


@router.post("/api/contracts/{contract_id}/move")
def move(contract_id: int, body: MoveBody, db: Session = Depends(get_db), _=Depends(require_auth)):
    if body.bed_id is not None and body.room_id is not None:
        raise HTTPException(400, "اختر سريراً أو غرفة")
    old = lock_contract(db, contract_id)
    target = UnitBody(bed_id=body.bed_id, room_id=body.room_id)
    if body.bed_id is None and body.room_id is None:
        target = UnitBody(bed_id=old.bed_id, room_id=old.room_id)
    same_unit = (target.bed_id, target.room_id) == (old.bed_id, old.room_id)
    if same_unit and body.monthly_rent == old.monthly_rent:
        raise HTTPException(400, "لم تغيّر المكان ولا الإيجار")
    if body.date < old.start_date:
        raise HTTPException(400, f"التاريخ قبل بداية العقد ({old.start_date})")
    if not same_unit and body.date > max(today(), old.start_date):
        raise HTTPException(400, "سجّل النقل يوم حدوثه، لا قبله")

    # الغرفتان تُقفلان بترتيب ثابت حتى لا يتعطل نقلان متعاكسان
    wanted = db.get(models.Bed, target.bed_id) if target.bed_id else None
    room_ids = {wanted.room_id if wanted else target.room_id, old.room_id or old.bed.room_id}
    for room_id in sorted(filter(None, room_ids)):
        get_room(db, room_id)
    room, beds = find_unit(db, target)
    if not same_unit:
        require_free(room, beds, body.date, exclude=[old])

    old_unit = old.unit
    if not same_unit:
        set_beds(old, "vacant")
    if body.date == old.start_date:  # من أول يوم: تصحيح للعقد نفسه لا فترة جديدة
        old.bed_id, old.room_id, old.monthly_rent = target.bed_id, target.room_id, body.monthly_rent
        new = old
        db.flush()
        db.refresh(old)
    else:
        new = models.Contract(
            tenant=old.tenant, bed_id=target.bed_id, room_id=target.room_id, previous=old,
            start_date=body.date, monthly_rent=body.monthly_rent, deposit=old.deposit,
            planned_end=old.planned_end, notes=old.notes)
        old.status, old.end_date = "ended", body.date - timedelta(days=1)
        old.deposit, old.planned_end = 0, None  # التأمين ينتقل مع العقد الجديد
        db.add(new)
        db.flush()
    require_end_after_start(new.planned_end, body.date)
    for bed in beds:
        bed.status = "occupied"
    if same_unit:
        log_action(db, f"تغيير إيجار {new.tenant.name} إلى {money(body.monthly_rent)} درهم من {body.date}")
    else:
        log_action(db, f"نقل {new.tenant.name} من {old_unit} إلى {new.unit} في {body.date}"
                       f" بإيجار {money(body.monthly_rent)} درهم")
    db.commit()
    return {"id": new.id}


@router.post("/api/contracts/{contract_id}/cancel")
def cancel_contract(contract_id: int, db: Session = Depends(get_db), _=Depends(require_auth)):
    """إلغاء حجز أو تسكين سُجّل بالخطأ، أو التراجع عن نقل."""
    c = lock_contract(db, contract_id)
    if ledger.live(c.payments) or ledger.live(c.charges):
        raise HTTPException(400, "على هذا العقد دفعات أو رسوم، ألغِها أولاً أو سجّل إخلاءً")
    unit, previous = c.unit, c.previous
    if previous:
        room, beds = find_unit(db, UnitBody(bed_id=previous.bed_id, room_id=previous.room_id))
        require_free(room, beds, previous.start_date, exclude=[c, previous])
    set_beds(c, "vacant")
    c.status = "cancelled"
    if previous:
        previous.status, previous.end_date = "active", None
        previous.deposit, previous.planned_end = c.deposit, c.planned_end
        set_beds(previous, "occupied")
        log_action(db, f"تراجع عن نقل أو تغيير إيجار {c.tenant.name}، عاد إلى {previous.unit}")
    else:
        deposit = f"، والتأمين {money(c.deposit)} درهم يُرد له إن استُلم" if c.deposit else ""
        log_action(db, f"إلغاء سكن أو حجز {c.tenant.name} في {unit}{deposit}")
    db.commit()
    return {"ok": True}


# ---------------------- الإخلاء والتصفية ----------------------

class EndBody(BaseModel):
    end_date: Day
    damages: MoneyOrZero = 0
    damages_reason: text(200) = ""


def close_contract(db: Session, contract_id: int, body: EndBody) -> models.Settlement:
    """ما للمستأجر (تأمين وزائد) يسدد ما عليه من الأقدم، والباقي يُرد له أو يبقى ديناً."""
    c = lock_contract(db, contract_id)
    if is_reserved(c):
        raise HTTPException(400, "لم يدخل بعد، استخدم إلغاء الحجز")
    require_end_after_start(body.end_date, c.start_date)
    if body.end_date > today():
        raise HTTPException(400, "الإخلاء يُسجَّل يوم الخروج، وللتاريخ القادم سجّل إشعار خروج")
    find_unit(db, UnitBody(bed_id=c.bed_id, room_id=c.room_id))

    c.status, c.end_date, c.planned_end = "ended", body.end_date, None
    set_beds(c, "vacant")
    month = month_of(body.end_date)
    rows = ledger.tenant_months(c.tenant, month)
    credit = round(sum(r["overpaid"] for r in rows), 2)
    owed = round(sum(r["remaining"] for r in rows), 2)
    settlement = models.Settlement(
        contract=c, end_date=body.end_date, deposit=c.deposit or 0, credit=credit, owed=owed,
        damages=body.damages, damages_reason=body.damages_reason, refund=0, still_owed=0)
    db.add(settlement)
    db.flush()
    if body.damages:
        c.charges.append(models.Charge(
            month=month, amount=body.damages, settlement_id=settlement.id,
            reason=body.damages_reason or "أضرار عند الخروج"))
        rows = ledger.tenant_months(c.tenant, month)

    # القيود: سحب الزائد من شهره، ثم تسديد الناقص منه ومن التأمين
    available = round((c.deposit or 0) + sum(r["overpaid"] for r in rows), 2)
    for row in rows:
        if row["overpaid"]:
            add_payment(db, c.tenant, row["month"], -row["overpaid"], SETTLEMENT,
                        settlement_id=settlement.id)
    for row in rows:
        amount = round(min(row["remaining"], available), 2)
        if amount > 0:
            available = round(available - amount, 2)
            add_payment(db, c.tenant, row["month"], amount, SETTLEMENT, settlement_id=settlement.id)
    settlement.refund = available
    settlement.still_owed = max(ledger.balance(c.tenant), 0)
    c.deposit_returned = True
    log_action(db, f"إخلاء {c.tenant.name} من {c.unit} في {body.end_date}: "
                   f"رُدّ له {money(settlement.refund)} وبقي عليه {money(settlement.still_owed)} درهم")
    return settlement


def settlement_out(s: models.Settlement) -> dict:
    return {"deposit": s.deposit, "credit": s.credit, "owed": s.owed, "damages": s.damages,
            "refund": s.refund, "still_owed": s.still_owed}


@router.post("/api/contracts/{contract_id}/end-preview")
def preview_end(contract_id: int, body: EndBody,
                db: Session = Depends(get_db), _=Depends(require_auth)):
    """نفس حساب الإخلاء تماماً، ثم يُتراجع عنه دون حفظ."""
    try:
        return settlement_out(close_contract(db, contract_id, body))
    finally:
        db.rollback()


@router.post("/api/contracts/{contract_id}/end")
def end_contract(contract_id: int, body: EndBody,
                 db: Session = Depends(get_db), _=Depends(require_auth)):
    settlement = close_contract(db, contract_id, body)
    out = {**settlement_out(settlement),
           "settlement_url": security.document_url("settlement", settlement.id)}
    db.commit()
    return out


@router.post("/api/contracts/{contract_id}/reopen")
def reopen_contract(contract_id: int, db: Session = Depends(get_db), _=Depends(require_auth)):
    """التراجع عن إخلاء سُجّل بالخطأ، مع قيود تصفيته."""
    c = lock_contract(db, contract_id, status="ended")
    if ledger.live_contracts(c.tenant)[-1] is not c:
        raise HTTPException(400, "يوجد سكن أحدث لهذا المستأجر")
    room, beds = find_unit(db, UnitBody(bed_id=c.bed_id, room_id=c.room_id))
    require_free(room, beds, c.start_date, exclude=[c])
    now = datetime.utcnow()
    undone = {s.id for s in ledger.live(c.settlements)}
    for s in ledger.live(c.settlements):
        s.voided_at = now
    for other in c.tenant.contracts:
        for p in ledger.live(other.payments):
            if p.settlement_id in undone:
                p.voided_at, p.void_reason = now, "تراجع عن الإخلاء"
        for x in ledger.live(other.charges):
            if x.settlement_id in undone:
                x.voided_at = now
    c.status, c.end_date, c.deposit_returned = "active", None, False
    set_beds(c, "occupied")
    log_action(db, f"تراجع عن إخلاء {c.tenant.name} من {c.unit}")
    db.commit()
    return {"ok": True}


# ---------------------- التنبيهات ----------------------

@router.get("/api/alerts")
def alerts(db: Session = Depends(get_db), _=Depends(require_auth)):
    now = today()
    out = {"arrivals": [], "leaving": [], "expiring_ids": [], "late": {"count": 0, "total": 0}}
    for t in ledger.with_history(db.query(models.Tenant)).filter_by(archived=False).all():
        owed = ledger.balance(t)
        if owed > 0:
            out["late"]["count"] += 1
            out["late"]["total"] = round(out["late"]["total"] + owed, 2)
        c = active_contract(t)
        if not c:
            continue
        item = {"tenant_id": t.id, "tenant": t.name, "unit": c.unit}
        if is_reserved(c) and c.start_date <= now + timedelta(days=7):
            out["arrivals"].append({**item, "date": c.start_date})
        if c.planned_end and c.planned_end <= now + timedelta(days=14):
            out["leaving"].append({**item, "date": c.planned_end})
        if t.id_expiry and t.id_expiry <= now + timedelta(days=30):
            out["expiring_ids"].append({**item, "date": t.id_expiry})
    for key in ("arrivals", "leaving", "expiring_ids"):
        out[key].sort(key=lambda x: x["date"])
    return out
