"""الجلسات، روابط الإيصالات الموقّعة، وحد محاولات الدخول."""
import hashlib
import hmac
import os
import secrets
import time

from fastapi import HTTPException, Request
from sqlalchemy.exc import IntegrityError

import models
from database import SessionLocal

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
SESSION_SECONDS = 7 * 24 * 3600
MAX_FAILED_LOGINS = 5
LOCK_SECONDS = 15 * 60

_failed_logins: dict[str, list[float]] = {}


def load_secret() -> bytes:
    """مفتاح عشوائي يُنشأ مرة واحدة ويُحفظ في قاعدة البيانات، فتبقى الروابط صالحة بعد كل نشر."""
    with SessionLocal() as db:
        row = db.get(models.AppSetting, "signing_secret")
        if row is None:
            row = models.AppSetting(key="signing_secret", value=secrets.token_hex(32))
            db.add(row)
            try:
                db.commit()
            except IntegrityError:  # عملية أخرى أنشأته في نفس اللحظة
                db.rollback()
                row = db.get(models.AppSetting, "signing_secret")
        return bytes.fromhex(row.value)


_secret = load_secret()


def _sign(message: str) -> str:
    return hmac.new(_secret, message.encode(), hashlib.sha256).hexdigest()


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


# ---------------------- الجلسات ----------------------

def _session_signature(expires: str) -> str:
    # كلمة المرور جزء من التوقيع: تغييرها يُنهي كل الجلسات القديمة
    return _sign(f"session:{expires}:{ADMIN_PASSWORD}")


def create_token() -> str:
    expires = str(int(time.time()) + SESSION_SECONDS)
    return f"{expires}.{_session_signature(expires)}"


def token_is_valid(token: str) -> bool:
    expires, _, signature = token.partition(".")
    if not ADMIN_PASSWORD or not _same(signature, _session_signature(expires)):
        return False
    return int(expires) > time.time()


# ---------------------- الدخول ----------------------

def _client_ip(request: Request) -> str:
    # على Render يصل الطلب عبر Cloudflare الذي يضبط هذه الترويسة؛
    # أما X-Forwarded-For فيمكن للعميل تزويرها. خارج Render لا نثق بأي منهما.
    if os.getenv("RENDER"):
        real_ip = request.headers.get("cf-connecting-ip")
        if real_ip:
            return real_ip
    return request.client.host if request.client else "unknown"


def check_password(request: Request, password: str) -> None:
    if not ADMIN_PASSWORD:
        raise HTTPException(503, "الدخول معطّل: اضبط المتغير ADMIN_PASSWORD في إعدادات الخادم")

    now = time.time()
    for ip in list(_failed_logins):
        recent = [at for at in _failed_logins[ip] if now - at < LOCK_SECONDS]
        if recent:
            _failed_logins[ip] = recent
        else:
            del _failed_logins[ip]

    ip = _client_ip(request)
    if len(_failed_logins.get(ip, [])) >= MAX_FAILED_LOGINS:
        raise HTTPException(429, "محاولات كثيرة خاطئة، حاول بعد 15 دقيقة")
    if not _same(password, ADMIN_PASSWORD):
        _failed_logins.setdefault(ip, []).append(now)
        raise HTTPException(401, "كلمة المرور غير صحيحة")
    _failed_logins.pop(ip, None)


# ---------------------- روابط المستندات ----------------------
# التوقيع يسمح بإرسال الرابط للمستأجر دون أن يخمّن روابط غيره

def document_url(kind: str, item_id: int) -> str:
    return f"/{kind}/{item_id}?sig={_sign(f'{kind}:{item_id}')}"


def receipt_url(payment_id: int) -> str:
    return document_url("receipt", payment_id)


def document_signature_is_valid(kind: str, item_id: int, signature: str) -> bool:
    return _same(signature, _sign(f"{kind}:{item_id}"))
