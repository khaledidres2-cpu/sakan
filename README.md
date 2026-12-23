# ساكن

نظام إدارة شقق السراير: عقود، دفعات، إيصالات، ومتأخرون.

## النشر على Render وNeon

1. في Neon أنشئ مشروعاً في منطقة Frankfurt، وانسخ رابط الاتصال (`postgresql://...`).
2. في Render اختر **New → Blueprint** واربط هذا المستودع. الإعدادات في `render.yaml`.
3. أدخل القيمتين عند الطلب:
   - `DATABASE_URL`: رابط Neon.
   - `ADMIN_PASSWORD`: كلمة مرور قوية للدخول.

تُنشأ الجداول والبيانات الأولية تلقائياً عند أول تشغيل. لا تكتب القيمتين في الكود.

## التشغيل المحلي

```bash
pip install -r requirements-dev.txt
ADMIN_PASSWORD=test uvicorn main:app --reload
```

بدون `DATABASE_URL` تُستخدم قاعدة SQLite محلية. الاختبارات: `pytest`.

## تعديل الجداول

بعد تغيير `models.py` أنشئ ترقية، وستُطبّق تلقائياً عند بدء التشغيل:

```bash
alembic revision --autogenerate -m "وصف التغيير"
```
