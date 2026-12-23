"""الشقق والغرف والسراير."""
import re
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy.orm import Session, selectinload

import models
from common import Money, active_contract, is_reserved, log_action, require_auth, visible
from database import get_db

router = APIRouter()


def contract_brief(c: models.Contract) -> dict:
    return {"id": c.id, "tenant_id": c.tenant_id, "tenant": c.tenant.name,
            "monthly_rent": c.monthly_rent, "start_date": c.start_date,
            "reserved": is_reserved(c), "planned_end": c.planned_end}


@router.get("/api/apartments")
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
            if whole and not is_reserved(whole):
                expected += whole.monthly_rent
            for bed in visible(room.beds):
                beds_total += 1
                active = active_contract(bed)
                if active and not is_reserved(active):
                    expected += active.monthly_rent
                holder = active or whole
                if holder and not is_reserved(holder):
                    beds_occupied += 1
                beds_out.append({
                    "id": bed.id, "code": bed.code, "position": bed.position,
                    "price": bed.default_price, "status": bed.status,
                    "contract": contract_brief(active) if active else None,
                })
            rooms_out.append({"id": room.id, "name": room.name,
                              "type": room.room_type, "beds": beds_out,
                              "contract": contract_brief(whole) if whole else None})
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


@router.post("/api/apartments")
def create_apartment(body: ApartmentBody, db: Session = Depends(get_db), _=Depends(require_auth)):
    require_unique(db.query(models.Apartment).all(), "name", body.name)
    apt = models.Apartment(name=body.name)
    db.add(apt)
    log_action(db, f"إضافة {body.name}")
    db.commit()
    return {"id": apt.id}


@router.patch("/api/apartments/{apartment_id}")
def rename_apartment(apartment_id: int, body: ApartmentBody,
                     db: Session = Depends(get_db), _=Depends(require_auth)):
    apt = get_apartment(db, apartment_id)
    require_unique(db.query(models.Apartment).all(), "name", body.name, apt)
    log_action(db, f"تغيير اسم {apt.name} إلى {body.name}")
    apt.name = body.name
    db.commit()
    return {"ok": True}


@router.delete("/api/apartments/{apartment_id}")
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


@router.post("/api/apartments/{apartment_id}/rooms")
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


@router.patch("/api/rooms/{room_id}")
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


@router.delete("/api/rooms/{room_id}")
def delete_room(room_id: int, db: Session = Depends(get_db), _=Depends(require_auth)):
    room = get_room(db, room_id)
    require_empty(room)
    room.archived = True
    log_action(db, f"حذف {room.name} من {room.apartment.name}")
    db.commit()
    return {"ok": True}


@router.post("/api/rooms/{room_id}/beds")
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


@router.patch("/api/beds/{bed_id}")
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


@router.delete("/api/beds/{bed_id}")
def delete_bed(bed_id: int, db: Session = Depends(get_db), _=Depends(require_auth)):
    bed = get_bed(db, bed_id)
    if active_contract(bed) or active_contract(bed.room):
        raise HTTPException(400, f"السرير {bed.code} مؤجّر، أخلِه أولاً")
    bed.archived = True
    log_action(db, f"حذف السرير {bed.code} من {bed.room.apartment.name}")
    db.commit()
    return {"ok": True}
