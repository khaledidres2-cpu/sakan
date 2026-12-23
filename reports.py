"""توليد كشف الحسابات كملف Excel."""
import io
from collections import defaultdict

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

HEADER_FILL = PatternFill("solid", fgColor="0E7C5A")
HEADER_FONT = Font(bold=True, color="FFFFFF")
TOTAL_FILL = PatternFill("solid", fgColor="E6F4EF")
SUMS = ("due", "paid", "remaining", "overpaid")


def _add_sheet(book, title, columns, rows, total=None):
    """columns: (المفتاح، العنوان، العرض)"""
    sheet = book.create_sheet(title)
    sheet.sheet_view.rightToLeft = True
    sheet.freeze_panes = "A2"
    sheet.append([heading for _, heading, _ in columns])
    for row in rows + ([total] if total else []):
        sheet.append([None] * len(columns))
        for index, (key, _, _) in enumerate(columns, 1):
            value = row.get(key)
            cell = sheet.cell(sheet.max_row, index, value)
            if isinstance(value, str):
                cell.data_type = "s"  # اسم يبدأ بـ = يبقى نصاً ولا يعمل كمعادلة
            elif isinstance(value, (int, float)):
                cell.number_format = "#,##0.##" if value % 1 else "#,##0"
            elif value is not None:
                cell.number_format = "yyyy-mm-dd hh:mm"
    for index, (_, _, width) in enumerate(columns, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
        head = sheet.cell(1, index)
        head.fill, head.font = HEADER_FILL, HEADER_FONT
        head.alignment = Alignment(horizontal="center")
        if total:
            last = sheet.cell(sheet.max_row, index)
            last.fill, last.font = TOTAL_FILL, Font(bold=True)
    if rows:
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{len(rows) + 1}"
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.fitToHeight = 0
    sheet.sheet_properties.pageSetUpPr.fitToPage = True


def _total(rows, keys, label_key):
    return {label_key: "الإجمالي", **{k: round(sum(r[k] for r in rows), 2) for k in keys}}


def build_accounts_workbook(statement: list[dict], payments: list[dict],
                            deposits: list[dict]) -> bytes:
    groups = defaultdict(lambda: dict.fromkeys(SUMS, 0))
    for row in statement:
        for key in SUMS:
            groups[row["month"], row["apartment"]][key] += row[key]
    summary = [{"month": month, "apartment": apartment, **{k: round(v, 2) for k, v in sums.items()}}
               for (month, apartment), sums in sorted(groups.items())]

    amounts = [("due", "المستحق", 13), ("paid", "المدفوع", 13),
               ("remaining", "المتبقي", 13), ("overpaid", "زائد", 11)]
    book = Workbook()
    book.remove(book.active)
    _add_sheet(book, "الملخص", [("month", "الشهر", 12), ("apartment", "الشقة", 18), *amounts],
               summary, _total(summary, SUMS, "month"))
    _add_sheet(book, "كشف المستأجرين", [
        ("month", "الشهر", 12), ("tenant", "المستأجر", 26), ("phone", "الهاتف", 16),
        ("unit", "السكن", 30), ("status", "الحالة", 10), ("rent", "الإيجار الشهري", 15),
        ("rent_due", "إيجار الأيام", 14), ("charges", "رسوم وخصم", 12), *amounts,
    ], statement, _total(statement, ("rent_due", "charges", *SUMS), "month"))
    _add_sheet(book, "الدفعات", [
        ("receipt_no", "رقم الإيصال", 17), ("paid_at", "تاريخ الاستلام", 18),
        ("month", "عن شهر", 12), ("tenant", "المستأجر", 26), ("unit", "السكن", 30),
        ("method", "طريقة الدفع", 14), ("amount", "المبلغ", 13), ("notes", "ملاحظات", 26),
    ], payments, _total(payments, ["amount"], "receipt_no"))
    _add_sheet(book, "التأمينات", [
        ("tenant", "المستأجر", 26), ("unit", "السكن", 30), ("start", "الدخول", 13),
        ("end", "الخروج", 13), ("deposit", "التأمين", 12), ("held", "محتفظ به الآن", 14),
        ("damages", "أضرار", 11), ("refund", "رُدّ عند الخروج", 15),
    ], deposits, _total(deposits, ("deposit", "held", "damages", "refund"), "tenant"))
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()
