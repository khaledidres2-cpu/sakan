"""المستندات المطبوعة: إيصال، استمارة دخول، مخالصة خروج."""
from html import escape

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

import models
import security
from common import local_time, money
from database import get_db
from payments import METHOD_NAMES

router = APIRouter()

STYLE = """
  body{font-family:'Segoe UI',Tahoma,Arial,sans-serif;background:#f4f4f4;margin:0;padding:20px}
  .doc{max-width:520px;margin:auto;background:#fff;border:1px solid #ddd;border-radius:12px;padding:28px}
  .head{text-align:center;border-bottom:2px solid #0e7c5a;padding-bottom:14px;margin-bottom:18px}
  .head h1{margin:0;color:#0e7c5a;font-size:26px}
  .head p{margin:4px 0 0;color:#777;font-size:14px}
  table{width:100%;border-collapse:collapse}
  td{padding:9px 4px;border-bottom:1px dashed #e5e5e5;font-size:15px}
  td:first-child{color:#666;width:42%}
  .amount{text-align:center;margin:18px 0 6px;font-size:28px;font-weight:bold;color:#0e7c5a}
  .void{text-align:center;color:#c0392b;border:2px solid #c0392b;border-radius:8px;padding:8px;font-weight:bold;margin-bottom:14px}
  .note{color:#555;font-size:13px;margin-top:16px;line-height:1.7}
  .sign{display:flex;justify-content:space-between;margin-top:44px;color:#666;font-size:14px}
  .sign div{border-top:1px solid #aaa;width:42%;text-align:center;padding-top:6px}
  .foot{text-align:center;color:#999;font-size:12px;margin-top:20px}
  .print-btn{display:block;margin:16px auto 0;padding:10px 26px;background:#0e7c5a;color:#fff;border:none;border-radius:8px;font-size:15px;cursor:pointer}
  @media print{.print-btn{display:none}body{background:#fff;padding:0}.doc{border:none}}
"""


def page(title: str, rows: list[tuple], amount: str = "", void: str = "", note: str = "",
         signatures: bool = False) -> HTMLResponse:
    """كل النصوص تُنقّى هنا؛ الصفوف الفارغة تُحذف."""
    table = "".join(f"<tr><td>{escape(label)}</td><td>{escape(str(value))}</td></tr>"
                    for label, value in rows if value not in (None, ""))
    parts = [
        f'<div class="head"><h1>ساكن</h1><p>{escape(title)}</p></div>',
        f'<div class="void">{escape(void)}</div>' if void else "",
        f"<table>{table}</table>",
        f'<div class="amount">{escape(amount)}</div>' if amount else "",
        f'<div class="note">{escape(note)}</div>' if note else "",
        '<div class="sign"><div>توقيع المستأجر</div><div>توقيع المسؤول</div></div>' if signatures else "",
        '<div class="foot">صادر من نظام ساكن لإدارة الشقق</div>',
        '<button class="print-btn" onclick="window.print()">🖨️ طباعة / حفظ PDF</button>',
    ]
    return HTMLResponse(f"""<!DOCTYPE html>
<html dir="rtl" lang="ar">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{escape(title)}</title>
<style>{STYLE}</style>
</head>
<body><div class="doc">{"".join(parts)}</div></body>
</html>""")


def find(db: Session, model, kind: str, item_id: int, sig: str):
    item = db.get(model, item_id) if security.document_signature_is_valid(kind, item_id, sig) else None
    if not item:
        raise HTTPException(404, "المستند غير موجود")
    return item


@router.get("/receipt/{payment_id}", response_class=HTMLResponse)
def receipt(payment_id: int, sig: str = "", db: Session = Depends(get_db)):
    p = find(db, models.Payment, "receipt", payment_id, sig)
    refund = p.amount < 0
    return page(
        "قيد رد مبلغ زائد" if refund else "إيصال استلام",
        [("رقم الإيصال", p.receipt_no), ("المستأجر", p.contract.tenant.name),
         ("السكن", p.contract.unit), ("عن شهر", p.month),
         ("طريقة الدفع", METHOD_NAMES.get(p.method, p.method)),
         ("التاريخ", f"{local_time(p.paid_at):%Y-%m-%d %H:%M}"), ("ملاحظات", p.notes)],
        amount=f"{money(abs(p.amount))} درهم",
        void=f"ملغى: {p.void_reason}" if p.voided_at else "")


@router.get("/checkin/{contract_id}", response_class=HTMLResponse)
def checkin(contract_id: int, sig: str = "", db: Session = Depends(get_db)):
    c = find(db, models.Contract, "checkin", contract_id, sig)
    t = c.tenant
    return page(
        "استمارة سكن",
        [("المستأجر", t.name), ("رقم الهوية", t.id_number), ("الجنسية", t.nationality),
         ("الهاتف", t.phone), ("للطوارئ", t.emergency_contact), ("السكن", c.unit),
         ("تاريخ الدخول", c.start_date), ("الخروج المتوقع", c.planned_end),
         ("الإيجار الشهري", f"{money(c.monthly_rent)} درهم"),
         ("التأمين", f"{money(c.deposit or 0)} درهم"), ("ملاحظات", c.notes)],
        void="ملغى" if c.status == "cancelled" else "",
        note="يُحسب شهرا الدخول والخروج بعدد أيام السكن. يُرد التأمين عند الخروج بعد خصم "
             "الإيجار غير المدفوع والأضرار إن وجدت.",
        signatures=True)


@router.get("/settlement/{settlement_id}", response_class=HTMLResponse)
def settlement_page(settlement_id: int, sig: str = "", db: Session = Depends(get_db)):
    s = find(db, models.Settlement, "settlement", settlement_id, sig)
    c = s.contract
    damages = f"{money(s.damages)} درهم" + (f" ({s.damages_reason})" if s.damages_reason else "")
    if s.still_owed:
        amount = f"باقٍ على المستأجر: {money(s.still_owed)} درهم"
        note = "هذا بيان حساب عند الخروج، ولا يُعد إبراءً حتى سداد المبلغ الباقي."
    else:
        amount = f"المردود للمستأجر: {money(s.refund)} درهم"
        note = "بتوقيع الطرفين تُعد الحسابات بينهما عن هذا السكن منتهية."
    return page(
        "مخالصة خروج",
        [("المستأجر", c.tenant.name), ("رقم الهوية", c.tenant.id_number), ("السكن", c.unit),
         ("تاريخ الخروج", s.end_date), ("له: التأمين", f"{money(s.deposit)} درهم"),
         ("له: مدفوع زائد", f"{money(s.credit)} درهم" if s.credit else ""),
         ("عليه: إيجار ورسوم", f"{money(s.owed)} درهم"),
         ("عليه: أضرار", damages if s.damages else "")],
        amount=amount, void="ملغاة: تم التراجع عن الإخلاء" if s.voided_at else "",
        note=note, signatures=True)
