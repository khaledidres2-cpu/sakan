import os

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

import models
from database import SessionLocal, get_db, migrate

migrate()

# تُستورد بعد الترقية لأن security يقرأ مفتاح التوقيع من القاعدة
import documents  # noqa: E402
import payments  # noqa: E402
import places  # noqa: E402
import security  # noqa: E402
import tenancy  # noqa: E402
from common import require_auth  # noqa: E402

app = FastAPI(title="ساكن - نظام إدارة شقق السراير")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

for part in (places, tenancy, payments, documents):
    app.include_router(part.router)


FIELD_NAMES = {
    "name": "الاسم", "phone": "الهاتف", "id_number": "رقم الهوية", "month": "الشهر",
    "amount": "المبلغ", "method": "طريقة الدفع", "monthly_rent": "الإيجار الشهري",
    "deposit": "التأمين", "start_date": "تاريخ الدخول", "end_date": "تاريخ الخروج",
    "default_price": "سعر السرير", "status": "الحالة", "price": "سعر السرير",
    "bed_price": "سعر السرير", "count": "عدد السراير", "code": "رمز السرير", "room_type": "نوع الغرفة",
    "nationality": "الجنسية", "id_expiry": "تاريخ انتهاء الهوية", "emergency_contact": "رقم الطوارئ",
    "reason": "السبب", "date": "التاريخ", "paid_on": "تاريخ الدفع", "damages": "الأضرار",
    "planned_end": "تاريخ الخروج المتوقع",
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


@app.get("/api/activity")
def activity(limit: int = 100, db: Session = Depends(get_db), _=Depends(require_auth)):
    rows = db.query(models.ActivityLog).order_by(
        models.ActivityLog.created_at.desc()).limit(limit).all()
    return [{"action": r.action, "at": r.created_at.isoformat()} for r in rows]
