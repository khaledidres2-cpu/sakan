"""أدوات مشتركة بين أجزاء الخادم."""
from datetime import date, datetime, timedelta, timezone
from typing import Annotated

from fastapi import Header, HTTPException, Query
from pydantic import Field, StringConstraints
from sqlalchemy.orm import Session

import models
import security

MONTH_PATTERN = r"^20\d{2}-(0[1-9]|1[0-2])$"
Month = Annotated[str, StringConstraints(pattern=MONTH_PATTERN)]
MonthQuery = Annotated[str, Query(pattern=MONTH_PATTERN)]
Money = Annotated[float, Field(gt=0, le=10_000_000, allow_inf_nan=False)]
MoneyOrZero = Annotated[float, Field(ge=0, le=10_000_000, allow_inf_nan=False)]

Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


def require_auth(authorization: str = Header(default="")):
    if not security.token_is_valid(authorization.removeprefix("Bearer ").strip()):
        raise HTTPException(status_code=401, detail="غير مصرح")
    return True


def log_action(db: Session, action: str):
    db.add(models.ActivityLog(action=action[:300]))


def local_time(utc: datetime) -> datetime:
    """توقيت الإمارات (بلا توقيت صيفي)؛ القاعدة تحفظ الوقت بتوقيت UTC."""
    return utc.replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=4))).replace(tzinfo=None)


def today() -> date:
    return local_time(datetime.utcnow()).date()


def month_of(day: date) -> str:
    return day.strftime("%Y-%m")


def money(amount: float) -> str:
    return f"{amount:,.2f}".removesuffix(".00")


def active_contract(owner):
    """العقد النشط لسرير أو غرفة أو مستأجر."""
    return next((c for c in owner.contracts if c.status == "active"), None)


def visible(items):
    return [item for item in items if not item.archived]


def is_reserved(c: models.Contract) -> bool:
    """حجز: لم يحن تاريخ الدخول. تغيير إيجار قادم لساكن حالي ليس حجزاً."""
    return c.status == "active" and c.start_date > today() and c.previous_id is None
