import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

if not DATABASE_URL:
    if os.getenv("RENDER"):  # قرص Render مؤقت: ملف SQLite يُمسح مع كل نشر
        raise RuntimeError("اضبط DATABASE_URL في إعدادات Render برابط الاتصال من Neon")
    DATABASE_URL = "sqlite:///./sakin.db"

if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

if DATABASE_URL.startswith("sqlite"):
    engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
else:
    # Neon يوقف القاعدة عند الخمول ويقطع الاتصالات: نفحص الاتصال قبل استخدامه
    engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_recycle=300)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
