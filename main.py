import calendar
import os
import re
from datetime import date, datetime, timedelta, timezone
from html import escape
from typing import Annotated, Literal, Optional

from fastapi import FastAPI, Depends, HTTPException, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field, StringConstraints, model_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from database import get_db, migrate, SessionLocal
import models

migrate()

import reports  # noqa: E402
import security  # noqa: E402 — يقرأ مفتاح التوقيع من الجداول المُنشأة أعلاه

app = FastAPI(title="ساكن - نظام إدارة شقق السراير")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------- التحقق من المدخلات ----------------------

MONTH_PATTERN = r"^20\d{2}-(0[1-9]|1[0-2])$"
Month = Annotated[str, StringConstraints(pattern=MONTH_PATTERN)]
MonthQuery = Annotated[str, Query(pattern=MONTH_PATTERN)]
Money = Annotated[float, Field(gt=0, le=10_000_000, allow_inf_nan=False)]
MoneyOrZero = Annotated[float, Field(ge=0, le=10_000_000, allow_inf_nan=False)]

FIELD_NAMES = {
    "name": "الاسم", "phone": "الهاتف", "id_number": "رقم الهوية", "month": "الشهر",
    "amount": "المبلغ", "method": "طريقة الدفع", "monthly_rent": "الإيجار الشهري",
    "deposit": "التأمين", "start_date": "تاريخ الدخول", "end_date": "تاريخ الخروج",
    "default_price": "سعر السرير", "status": "الحالة", "price": "سعر السرير",
    "bed_price": "سعر السرير", "count": "عدد السراير", "code": "رمز السرير", "room_type": "نوع الغرفة",
}


@app.exception_handler(RequestValidationError)
def invalid_input(_: Request, exc: RequestValidationError):
    fields = {str(e["loc"][-1]) for e in exc.errors()}
    names = "، ".join(sorted(FIELD_NAMES.get(f, f) for f in fields))
    return JSONResponse(status_code=422, content={"detail": f"قيمة غير صالحة: {names}"})


# ---------------------- تقديم الواجهة ----------------------

@app.get("/", response_class=HTMLResponse)
def serve_frontend():
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
    if os.path.exists(html_path):
        return FileResponse(html_path, media_type="text/html")
    return HTMLResponse("<h1>ساكن API running — index.html not found</h1>")


# ---------------------- المصادقة ----------------------

def require_auth(authorization: str = Header(default="")):
    if not security.token_is_valid(authorization.removeprefix("Bearer ").strip()):
        raise HTTPException(status_code=401, detail="غير مصرح")
    return True


class LoginBody(BaseModel):
    password: str


@app.post("/api/login")
def login(body: LoginBody, request: Request):
    security.check_password(request, body.password)
    return {"token": security.create_token(), "role": "manager"}


# ---------------------- زرع البيانات الأولية ----------------------

def seed_if_empty():
    db = SessionLocal()
    try:
        if db.query(models.Apartment).count() > 0:
            return
        for apt_name in ["شقة 1", "شقة 2"]:
            apt = models.Apartment(name=apt_name)
            db.add(apt)
            db.flush()

            master = models.Room(apartment_id=apt.id, name="غرفة ماستر", room_type="master")
            regular = models.Room(apartment_id=apt.id, name="غرفة عادية", room_type="regular")
            hall = models.Room(apartment_id=apt.id, name="الصالة", room_type="hall")
            db.add_all([master, regular, hall])
            db.flush()

            for i in range(1, 5):
                db.add(models.Bed(room_id=master.id, code=f"M{i}",
                                  position="single", default_price=800))
            for i in range(1, 5):
                db.add(models.Bed(room_id=regular.id, code=f"R{i}-سفلي",
                                  position="lower", default_price=500))
                db.add(models.Bed(room_id=regular.id, code=f"R{i}-علوي",
                                  position="upper", default_price=500))
            for i in range(1, 8):
                db.add(models.Bed(room_id=hall.id, code=f"S{i}-سفلي",
                                  position="lower", default_price=500))
                db.add(models.Bed(room_id=hall.id, code=f"S{i}-علوي",
                                  position="upper", default_price=500))
        db.commit()
    finally:
        db.close()


seed_if_empty()


def log_action(db: Session, action: str):
    db.add(models.ActivityLog(action=action))


# ---------------------- الشقق والسراير ----------------------

def active_contract(owner):
    """العقد النشط لسرير أو غرفة أو مستأجر."""
    return next((c for c in owner.contracts if c.status == "active"), None)


def visible(items):
    return [item for item in items if not item.archived]


@app.get("/api/apartments")
def list_apartments(db: Session = Depends(get_db), _=Depends(require_auth)):
    result = []
    rooms = selectinload(models.Apartment.rooms)
    beds = rooms.selectinload(models.Room.beds)
    apartments = db.query(models.Apartment).filter_by(archived=False).options(
        rooms.selectinload(models.Room.contracts).joinedload(models.Contract.tenant),
        beds.selectinload(models.Bed.contracts).joinedload(models.Contract.tenant),
    ).order_by(models.Apartment.id).all()
    for apt in apartments:
        beds_total, beds_occupied, expected = 0, 0, 0.0
        rooms_out = []
        for room in visible(apt.rooms):
            beds_out = []
            whole = active_contract(room)
            if whole:
                expected += whole.monthly_rent
            for bed in visible(room.beds):
                beds_total += 1
                active = active_contract(bed)
                if active:
                    expected += active.monthly_rent
                if active or whole:
                    beds_occupied += 1
                beds_out.append({
                    "id": bed.id, "code": bed.code, "position": bed.position,
                    "price": bed.default_price, "status": bed.status,
                    "tenant": active.tenant.name if active else None,
                    "contract_id": active.id if active else None,
                })
            rooms_out.append({"id": room.id, "name": room.name,
                              "type": room.room_type, "beds": beds_out,
                              "contract": {
                                  "id": whole.id, "tenant": whole.tenant.name,
                                  "monthly_rent": whole.monthly_rent,
                              } if whole else None})
        result.append({
            "id": apt.id, "name": apt.name, "rooms": rooms_out,
            "beds_total": beds_total, "beds_occupied": beds_occupied,
            "occupancy_pct": round(beds_occupied / beds_total * 100) if beds_total else 0,
            "expected_monthly_income": expected,
        })
    return result


# ---------------------- إدارة الشقق والغرف والسراير ----------------------

PlaceName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
BedCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)]
BED_PREFIX = {"master": "M", "regular": "R", "hall": "S"}


def get_apartment(db: Session, apartment_id: int) -> models.Apartment:
    """يقفل الشقة حتى لا يتكرر اسم أو رمز بسبب طلبين متزامنين."""
    apt = db.get(models.Apartment, apartment_id, with_for_update=True, populate_existing=True)
    if not apt or apt.archived:
        raise HTTPException(404, "الشقة غير موجودة")
    return apt


def get_room(db: Session, room_id: int) -> models.Room:
    """يقفل الغرفة: التسكين والتعديل والحذف فيها لا تتداخل."""
    room = db.get(models.Room, room_id, with_for_update=True, populate_existing=True)
    if not room or room.archived:
        raise HTTPException(404, "الغرفة غير موجودة")
    return room


def get_bed(db: Session, bed_id: int) -> models.Bed:
    bed = db.get(models.Bed, bed_id)
    if not bed:
        raise HTTPException(404, "السرير غير موجود")
    get_room(db, bed.room_id)
    db.refresh(bed)  # قد يكون تغيّر أثناء انتظار القفل
    if bed.archived:
        raise HTTPException(404, "السرير غير موجود")
    return bed


def require_unique(items, field: str, value: str, current=None):
    if any(getattr(i, field) == value for i in visible(items) if i is not current):
        raise HTTPException(400, f"الاسم «{value}» مستخدم من قبل")


def require_empty(room: models.Room):
    if active_contract(room):
        raise HTTPException(400, f"{room.name} مؤجرة، أخلِها أولاً")
    for bed in visible(room.beds):
        if active_contract(bed):
            raise HTTPException(400, f"السرير {bed.code} في {room.name} مؤجّر، أخلِه أولاً")


def add_beds(db: Session, room: models.Room, count: int, bunk: bool, price: float):
    """يكمل ترقيم الشقة (R5 بعد R4) ويشمل المحذوف حتى لا يتكرر رمز في الكشوف القديمة."""
    prefix = BED_PREFIX.get(room.room_type, "B")
    used = [int(m[1]) for r in room.apartment.rooms for b in r.beds
            if (m := re.match(rf"{prefix}(\d+)", b.code))]
    number = max(used, default=0) + 1
    for i in range(count):
        if bunk:
            position, name = ("lower", "سفلي") if i % 2 == 0 else ("upper", "علوي")
            code = f"{prefix}{number + i // 2}-{name}"
        else:
            position, code = "single", f"{prefix}{number + i}"
        db.add(models.Bed(room_id=room.id, code=code, position=position, default_price=price))


class ApartmentBody(BaseModel):
    name: PlaceName


@app.post("/api/apartments")
def create_apartment(body: ApartmentBody, db: Session = Depends(get_db), _=Depends(require_auth)):
    require_unique(db.query(models.Apartment).all(), "name", body.name)
    apt = models.Apartment(name=body.name)
    db.add(apt)
    log_action(db, f"إضافة {body.name}")
    db.commit()
    return {"id": apt.id}


@app.patch("/api/apartments/{apartment_id}")
def rename_apartment(apartment_id: int, body: ApartmentBody,
                     db: Session = Depends(get_db), _=Depends(require_auth)):
    apt = get_apartment(db, apartment_id)
    require_unique(db.query(models.Apartment).all(), "name", body.name, apt)
    log_action(db, f"تغيير اسم {apt.name} إلى {body.name}")
    apt.name = body.name
    db.commit()
    return {"ok": True}


@app.delete("/api/apartments/{apartment_id}")
def delete_apartment(apartment_id: int, db: Session = Depends(get_db), _=Depends(require_auth)):
    apt = get_apartment(db, apartment_id)
    for room in visible(apt.rooms):
        require_empty(get_room(db, room.id))
    apt.archived = True
    log_action(db, f"حذف {apt.name}")
    db.commit()
    return {"ok": True}


class BedsBody(BaseModel):
    count: Annotated[int, Field(ge=1, le=50)]
    bunk: bool = False  # طابقين: كل رقم له سفلي وعلوي
    price: Money


class RoomBody(BedsBody):
    name: PlaceName
    room_type: Literal["master", "regular", "hall"] = "regular"


@app.post("/api/apartments/{apartment_id}/rooms")
def create_room(apartment_id: int, body: RoomBody,
                db: Session = Depends(get_db), _=Depends(require_auth)):
    apt = get_apartment(db, apartment_id)
    require_unique(apt.rooms, "name", body.name)
    room = models.Room(apartment=apt, name=body.name, room_type=body.room_type)
    db.add(room)
    db.flush()
    add_beds(db, room, body.count, body.bunk, body.price)
    log_action(db, f"إضافة {body.name} في {apt.name} وفيها {body.count} سرير")
    db.commit()
    return {"id": room.id}


class RoomUpdate(BaseModel):
    name: Optional[PlaceName] = None
    bed_price: Optional[Money] = None  # يُطبّق على كل سراير الغرفة


@app.patch("/api/rooms/{room_id}")
def update_room(room_id: int, body: RoomUpdate,
                db: Session = Depends(get_db), _=Depends(require_auth)):
    room = get_room(db, room_id)
    if body.name is not None and body.name != room.name:
        require_unique(get_apartment(db, room.apartment_id).rooms, "name", body.name, room)
        log_action(db, f"تغيير اسم {room.name} في {room.apartment.name} إلى {body.name}")
        room.name = body.name
    if body.bed_price is not None:
        for bed in visible(room.beds):
            bed.default_price = body.bed_price
        log_action(db, f"تعديل سعر سراير {room.name} في {room.apartment.name} إلى {body.bed_price:g}")
    db.commit()
    return {"ok": True}


@app.delete("/api/rooms/{room_id}")
def delete_room(room_id: int, db: Session = Depends(get_db), _=Depends(require_auth)):
    room = get_room(db, room_id)
    require_empty(room)
    room.archived = True
    log_action(db, f"حذف {room.name} من {room.apartment.name}")
    db.commit()
    return {"ok": True}


@app.post("/api/rooms/{room_id}/beds")
def create_beds(room_id: int, body: BedsBody,
                db: Session = Depends(get_db), _=Depends(require_auth)):
    room = get_room(db, room_id)
    get_apartment(db, room.apartment_id)
    add_beds(db, room, body.count, body.bunk, body.price)
    log_action(db, f"إضافة {body.count} سرير إلى {room.name} في {room.apartment.name}")
    db.commit()
    return {"ok": True}


class BedUpdate(BaseModel):
    code: Optional[BedCode] = None
    default_price: Optional[Money] = None
    status: Optional[Literal["vacant", "maintenance"]] = None  # "occupied" يضبطها العقد فقط


@app.patch("/api/beds/{bed_id}")
def update_bed(bed_id: int, body: BedUpdate,
               db: Session = Depends(get_db), _=Depends(require_auth)):
    bed = get_bed(db, bed_id)
    if body.status is not None and (active_contract(bed) or active_contract(bed.room)):
        raise HTTPException(400, f"السرير {bed.code} مشغول بعقد نشط")
    if body.code is not None and body.code != bed.code:
        apt = get_apartment(db, bed.room.apartment_id)
        require_unique([b for r in visible(apt.rooms) for b in r.beds], "code", body.code, bed)
        log_action(db, f"تغيير رمز السرير {bed.code} في {apt.name} إلى {body.code}")
        bed.code = body.code
    if body.default_price is not None and body.default_price != bed.default_price:
        log_action(db, f"تعديل سعر السرير {bed.code} من {bed.default_price:g} إلى {body.default_price:g}")
        bed.default_price = body.default_price
    if body.status is not None:
        log_action(db, f"تغيير حالة السرير {bed.code} إلى {body.status}")
        bed.status = body.status
    db.commit()
    return {"ok": True}


@app.delete("/api/beds/{bed_id}")
def delete_bed(bed_id: int, db: Session = Depends(get_db), _=Depends(require_auth)):
    bed = get_bed(db, bed_id)
    if active_contract(bed) or active_contract(bed.room):
        raise HTTPException(400, f"السرير {bed.code} مؤجّر، أخلِه أولاً")
    bed.archived = True
    log_action(db, f"حذف السرير {bed.code} من {bed.room.apartment.name}")
    db.commit()
    return {"ok": True}


# ---------------------- المستأجرين ----------------------

class TenantBody(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
    phone: Annotated[str, StringConstraints(max_length=30)] = ""
    id_number: Annotated[str, StringConstraints(max_length=50)] = ""
    notes: str = ""


@app.get("/api/tenants")
def list_tenants(db: Session = Depends(get_db), _=Depends(require_auth)):
    out = []
    for t in db.query(models.Tenant).order_by(models.Tenant.name).all():
        active = active_contract(t)
        out.append({
            "id": t.id, "name": t.name, "phone": t.phone,
            "id_number": t.id_number, "notes": t.notes,
            "unit": active.unit if active else None,
            "contract_id": active.id if active else None,
        })
    return out


@app.post("/api/tenants")
def create_tenant(body: TenantBody, db: Session = Depends(get_db), _=Depends(require_auth)):
    t = models.Tenant(**body.model_dump())
    db.add(t)
    log_action(db, f"إضافة مستأجر جديد: {body.name}")
    db.commit()
    db.refresh(t)
    return {"id": t.id}


@app.patch("/api/tenants/{tenant_id}")
def update_tenant(tenant_id: int, body: TenantBody,
                  db: Session = Depends(get_db), _=Depends(require_auth)):
    t = db.get(models.Tenant, tenant_id)
    if not t:
        raise HTTPException(404, "المستأجر غير موجود")
    for k, v in body.model_dump().items():
        setattr(t, k, v)
    db.commit()
    return {"ok": True}


# ---------------------- العقود ----------------------

class ContractBody(BaseModel):
    tenant_id: int
    bed_id: Optional[int] = None
    room_id: Optional[int] = None  # الغرفة كاملة بعقد واحد
    start_date: date
    monthly_rent: Money
    deposit: MoneyOrZero = 0
    notes: str = ""

    @model_validator(mode="after")
    def bed_or_room(self):
        if (self.bed_id is None) == (self.room_id is None):
            raise ValueError("اختر سريراً أو غرفة")
        return self


@app.post("/api/contracts")
def create_contract(body: ContractBody, db: Session = Depends(get_db), _=Depends(require_auth)):
    tenant = db.get(models.Tenant, body.tenant_id, with_for_update=True)
    if not tenant:
        raise HTTPException(404, "المستأجر غير موجود")
    bed = get_bed(db, body.bed_id) if body.bed_id is not None else None
    room = bed.room if bed else get_room(db, body.room_id)
    if room.apartment.archived:
        raise HTTPException(404, "الشقة غير موجودة")
    if active_contract(room):
        raise HTTPException(400, f"{room.name} مؤجرة كاملة بعقد نشط")
    beds = [bed] if bed else visible(room.beds)
    if not beds:
        raise HTTPException(400, f"أضف سريراً إلى {room.name} أولاً")
    for b in beds:
        if active_contract(b):
            raise HTTPException(400, f"السرير {b.code} مشغول بعقد نشط")
        if b.status == "maintenance":
            raise HTTPException(400, f"السرير {b.code} تحت الصيانة")
    current = active_contract(tenant)
    if current:
        raise HTTPException(400, f"{tenant.name} ساكن حالياً في {current.unit}")
    c = models.Contract(**body.model_dump())
    for b in beds:
        b.status = "occupied"
    db.add(c)
    db.flush()
    log_action(db, f"تسكين {tenant.name} في {c.unit} بإيجار {body.monthly_rent:g} درهم")
    db.commit()
    db.refresh(c)
    return {"id": c.id}


class EndContractBody(BaseModel):
    end_date: date
    deposit_returned: bool = True
    notes: str = ""


@app.post("/api/contracts/{contract_id}/end")
def end_contract(contract_id: int, body: EndContractBody,
                 db: Session = Depends(get_db), _=Depends(require_auth)):
    c = db.get(models.Contract, contract_id, with_for_update=True)
    if not c or c.status != "active":
        raise HTTPException(404, "لا يوجد عقد نشط بهذا الرقم")
    if body.end_date < c.start_date:
        raise HTTPException(400, f"تاريخ الخروج قبل تاريخ الدخول ({c.start_date})")
    c.status = "ended"
    c.end_date = body.end_date
    c.deposit_returned = body.deposit_returned
    if body.notes:
        c.notes = ((c.notes or "") + "\n" + body.notes).strip()
    for bed in (c.room.beds if c.room else [c.bed]):
        bed.status = "vacant"
    dep = "مع إرجاع التأمين" if body.deposit_returned else "بدون إرجاع التأمين"
    log_action(db, f"إخلاء {c.tenant.name} من {c.unit} ({dep})")
    db.commit()
    # تصفية شهر الخروج: قد يكون على المستأجر باقٍ أو له مبلغ زائد
    return month_balance(c, body.end_date.strftime("%Y-%m"))


# ---------------------- الدفعات ----------------------

def local_time(utc: datetime) -> datetime:
    """توقيت الإمارات (بلا توقيت صيفي)؛ القاعدة تحفظ الوقت بتوقيت UTC."""
    return utc.replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=4))).replace(tzinfo=None)


def month_due(c: models.Contract, month: str) -> float:
    """المستحق عن الشهر بعدد أيام السكن، شاملاً يومي الدخول والخروج، مقرّباً لأقرب درهم."""
    year, number = map(int, month.split("-"))
    days_in_month = calendar.monthrange(year, number)[1]
    first = max(c.start_date, date(year, number, 1))
    last = min(c.end_date or date.max, date(year, number, days_in_month))
    days = (last - first).days + 1
    if days <= 0:
        return 0
    if days == days_in_month:
        return c.monthly_rent
    return round(c.monthly_rent * days / days_in_month)


def month_balance(c: models.Contract, month: str) -> dict:
    due = month_due(c, month)
    paid = round(sum(p.amount for p in c.payments if p.month == month), 2)
    return {"due": due, "paid": paid,
            "remaining": max(round(due - paid, 2), 0),
            "overpaid": max(round(paid - due, 2), 0)}


@app.get("/api/contracts/{contract_id}/balance")
def contract_balance(contract_id: int, month: MonthQuery,
                     db: Session = Depends(get_db), _=Depends(require_auth)):
    c = db.get(models.Contract, contract_id)
    if not c:
        raise HTTPException(404, "العقد غير موجود")
    return month_balance(c, month)


def next_receipt_no(db: Session) -> str:
    year = datetime.utcnow().year
    count = db.query(models.Payment).filter(
        models.Payment.receipt_no.like(f"SKN-{year}-%")).count()
    return f"SKN-{year}-{count + 1:04d}"


class PaymentBody(BaseModel):
    contract_id: int
    month: Month
    amount: Money
    method: Literal["cash", "transfer", "other"] = "cash"
    notes: str = ""


@app.post("/api/payments")
def create_payment(body: PaymentBody, db: Session = Depends(get_db), _=Depends(require_auth)):
    c = db.get(models.Contract, body.contract_id, with_for_update=True)
    if not c:
        raise HTTPException(404, "العقد غير موجود")
    balance = month_balance(c, body.month)
    if balance["due"] == 0:
        raise HTTPException(400, f"شهر {body.month} خارج مدة العقد")
    remaining = balance["remaining"]
    if remaining == 0:
        raise HTTPException(400, f"إيجار شهر {body.month} مدفوع بالكامل")
    if body.amount > remaining:
        raise HTTPException(400, f"المبلغ أكبر من المتبقي لشهر {body.month}: {remaining:,.2f} درهم")
    p = models.Payment(receipt_no=next_receipt_no(db), **body.model_dump())
    db.add(p)
    log_action(db, f"استلام {body.amount} درهم من {c.tenant.name} عن شهر {body.month} — إيصال {p.receipt_no}")
    try:
        db.commit()
    except IntegrityError:  # دفعة أخرى أخذت رقم الإيصال نفسه في نفس اللحظة
        db.rollback()
        raise HTTPException(409, "لم تُسجل الدفعة، حاول مرة أخرى")
    db.refresh(p)
    return {"id": p.id, "receipt_no": p.receipt_no, "receipt_url": security.receipt_url(p.id)}


@app.get("/api/payments")
def list_payments(month: Annotated[Optional[str], Query(pattern=MONTH_PATTERN)] = None,
                  db: Session = Depends(get_db), _=Depends(require_auth)):
    q = db.query(models.Payment).options(
        joinedload(models.Payment.contract).joinedload(models.Contract.tenant),
        joinedload(models.Payment.contract).joinedload(models.Contract.bed),
    ).order_by(models.Payment.paid_at.desc())
    if month:
        q = q.filter(models.Payment.month == month)
    return [{
        "id": p.id, "receipt_no": p.receipt_no, "month": p.month,
        "amount": p.amount, "method": p.method,
        "paid_at": p.paid_at.isoformat(),
        "tenant": p.contract.tenant.name, "unit": p.contract.unit,
        "receipt_url": security.receipt_url(p.id),
    } for p in q.all()]


@app.get("/api/late")
def late_report(month: MonthQuery, db: Session = Depends(get_db), _=Depends(require_auth)):
    out = []
    contracts = db.query(models.Contract).options(
        joinedload(models.Contract.tenant), joinedload(models.Contract.bed),
        joinedload(models.Contract.room), selectinload(models.Contract.payments)).all()
    for c in contracts:  # تشمل العقود المنتهية حتى لا تضيع ديون المغادرين
        balance = month_balance(c, month)
        if balance["remaining"] > 0:
            out.append({
                "contract_id": c.id, "tenant": c.tenant.name,
                "phone": c.tenant.phone, "unit": c.unit,
                "monthly_rent": c.monthly_rent, "ended": c.status == "ended",
                **balance,
            })
    return out


@app.get("/api/summary")
def month_summary(month: MonthQuery, db: Session = Depends(get_db), _=Depends(require_auth)):
    payments = db.query(models.Payment).filter_by(month=month).all()
    total = sum(p.amount for p in payments)
    active = db.query(models.Contract).filter_by(status="active").count()
    return {
        "month": month,
        "total_collected": total,
        "payments_count": len(payments),
        "active_contracts": active,
    }


# ---------------------- كشف الحسابات ----------------------

METHOD_NAMES = {"cash": "نقدي", "transfer": "تحويل", "other": "أخرى"}


def months_between(first: str, last: str) -> list[str]:
    start, end = (int(m[:4]) * 12 + int(m[5:]) - 1 for m in (first, last))
    if not 0 <= end - start < 24:
        raise HTTPException(400, "اختر فترة صحيحة لا تتجاوز 24 شهراً")
    return [f"{n // 12}-{n % 12 + 1:02d}" for n in range(start, end + 1)]


@app.get("/api/reports/accounts.xlsx")
def accounts_report(from_month: MonthQuery, to_month: MonthQuery,
                    db: Session = Depends(get_db), _=Depends(require_auth)):
    months = months_between(from_month, to_month)
    contracts = db.query(models.Contract).options(
        joinedload(models.Contract.tenant), joinedload(models.Contract.bed),
        joinedload(models.Contract.room), selectinload(models.Contract.payments),
    ).order_by(models.Contract.id).all()

    statement = []
    for month in months:
        for c in contracts:
            balance = month_balance(c, month)
            if balance["due"] or balance["paid"]:
                statement.append({
                    "month": month, "apartment": c.apartment.name, "tenant": c.tenant.name,
                    "phone": c.tenant.phone, "unit": c.unit,
                    "status": "نشط" if c.status == "active" else "غادر",
                    "rent": c.monthly_rent, **balance})
    payments = [{
        "receipt_no": p.receipt_no, "paid_at": local_time(p.paid_at), "month": p.month,
        "tenant": c.tenant.name, "unit": c.unit,
        "method": METHOD_NAMES.get(p.method, p.method), "amount": p.amount,
    } for c in contracts for p in c.payments if p.month in months]
    payments.sort(key=lambda p: p["paid_at"])

    return Response(
        reports.build_accounts_workbook(statement, payments),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition":
                 f'attachment; filename="sakan-{from_month}_{to_month}.xlsx"'})


@app.get("/api/activity")
def activity(limit: int = 100, db: Session = Depends(get_db), _=Depends(require_auth)):
    rows = db.query(models.ActivityLog).order_by(
        models.ActivityLog.created_at.desc()).limit(limit).all()
    return [{"action": r.action, "at": r.created_at.isoformat()} for r in rows]


# ---------------------- الإيصال ----------------------

@app.get("/receipt/{payment_id}", response_class=HTMLResponse)
def receipt_view(payment_id: int, sig: str = "", db: Session = Depends(get_db)):
    if not security.receipt_signature_is_valid(payment_id, sig):
        raise HTTPException(404, "الإيصال غير موجود")
    p = db.get(models.Payment, payment_id)
    if not p:
        raise HTTPException(404, "الإيصال غير موجود")
    c = p.contract
    amount = f"{p.amount:,.2f}".removesuffix(".00")
    html = f"""<!DOCTYPE html>
<html dir="rtl" lang="ar">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>إيصال {p.receipt_no}</title>
<style>
  body{{font-family:'Segoe UI',Tahoma,Arial,sans-serif;background:#f4f4f4;margin:0;padding:20px}}
  .receipt{{max-width:480px;margin:auto;background:#fff;border:1px solid #ddd;border-radius:12px;padding:28px}}
  .head{{text-align:center;border-bottom:2px solid #0e7c5a;padding-bottom:14px;margin-bottom:18px}}
  .head h1{{margin:0;color:#0e7c5a;font-size:26px}}
  .head p{{margin:4px 0 0;color:#777;font-size:13px}}
  table{{width:100%;border-collapse:collapse}}
  td{{padding:9px 4px;border-bottom:1px dashed #e5e5e5;font-size:15px}}
  td:first-child{{color:#666;width:42%}}
  .amount{{text-align:center;margin:18px 0 6px}}
  .amount span{{font-size:30px;font-weight:bold;color:#0e7c5a}}
  .foot{{text-align:center;color:#999;font-size:12px;margin-top:16px}}
  .print-btn{{display:block;margin:16px auto 0;padding:10px 26px;background:#0e7c5a;color:#fff;border:none;border-radius:8px;font-size:15px;cursor:pointer}}
  @media print{{.print-btn{{display:none}}body{{background:#fff}}}}
</style>
</head>
<body>
<div class="receipt">
  <div class="head"><h1>ساكن</h1><p>إيصال استلام إيجار</p></div>
  <table>
    <tr><td>رقم الإيصال</td><td><b>{p.receipt_no}</b></td></tr>
    <tr><td>المستأجر</td><td>{escape(c.tenant.name)}</td></tr>
    <tr><td>السكن</td><td>{escape(c.unit)}</td></tr>
    <tr><td>عن شهر</td><td>{escape(p.month)}</td></tr>
    <tr><td>طريقة الدفع</td><td>{"نقدي" if p.method=="cash" else ("تحويل" if p.method=="transfer" else escape(p.method))}</td></tr>
    <tr><td>تاريخ الاستلام</td><td>{local_time(p.paid_at):%Y-%m-%d %H:%M}</td></tr>
  </table>
  <div class="amount"><span>{amount} درهم</span></div>
  <div class="foot">هذا الإيصال صادر من نظام ساكن لإدارة الشقق</div>
  <button class="print-btn" onclick="window.print()">🖨️ طباعة / حفظ PDF</button>
</div>
</body>
</html>"""
    return HTMLResponse(html)
