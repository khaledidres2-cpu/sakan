from sqlalchemy import (
    CheckConstraint, Column, Integer, String, Float, Date, DateTime, ForeignKey, Text, Boolean, false
)
from sqlalchemy.orm import relationship
from datetime import datetime
from database import Base


class Apartment(Base):
    __tablename__ = "apartments"
    id = Column(Integer, primary_key=True)
    name = Column(String(100), nullable=False)          # شقة 1 / شقة 2
    archived = Column(Boolean, nullable=False, default=False, server_default=false())  # محذوف مع حفظ سجله
    rooms = relationship("Room", back_populates="apartment", cascade="all, delete", order_by="Room.id")


class Room(Base):
    __tablename__ = "rooms"
    id = Column(Integer, primary_key=True)
    apartment_id = Column(Integer, ForeignKey("apartments.id"), nullable=False)
    name = Column(String(100), nullable=False)           # غرفة ماستر / غرفة عادية / الصالة
    room_type = Column(String(20), nullable=False)       # master / regular / hall
    archived = Column(Boolean, nullable=False, default=False, server_default=false())  # محذوف مع حفظ سجله
    apartment = relationship("Apartment", back_populates="rooms")
    beds = relationship("Bed", back_populates="room", cascade="all, delete", order_by="Bed.id")
    contracts = relationship("Contract", back_populates="room")


class Bed(Base):
    __tablename__ = "beds"
    id = Column(Integer, primary_key=True)
    room_id = Column(Integer, ForeignKey("rooms.id"), nullable=False)
    code = Column(String(20), nullable=False)            # M1, R3-علوي, S7-سفلي
    position = Column(String(10), default="single")      # upper / lower / single
    default_price = Column(Float, nullable=False)        # 800 أو 500
    status = Column(String(20), default="vacant")        # vacant / occupied / maintenance
    archived = Column(Boolean, nullable=False, default=False, server_default=false())  # محذوف مع حفظ سجله
    room = relationship("Room", back_populates="beds")
    contracts = relationship("Contract", back_populates="bed")


class Tenant(Base):
    __tablename__ = "tenants"
    id = Column(Integer, primary_key=True)
    name = Column(String(150), nullable=False)
    phone = Column(String(30), default="")
    id_number = Column(String(50), default="")           # رقم الهوية/الإقامة
    nationality = Column(String(60), default="")
    id_expiry = Column(Date)
    emergency_contact = Column(String(150), default="")  # اسم ورقم قريب للطوارئ
    notes = Column(Text, default="")
    archived = Column(Boolean, nullable=False, default=False, server_default=false())
    created_at = Column(DateTime, default=datetime.utcnow)
    contracts = relationship("Contract", back_populates="tenant", order_by="Contract.id")


class Contract(Base):
    """عقد على سرير واحد (bed_id) أو على غرفة كاملة (room_id)."""
    __tablename__ = "contracts"
    __table_args__ = (
        CheckConstraint("(bed_id IS NULL) <> (room_id IS NULL)", name="contracts_bed_or_room"),
    )
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False)
    bed_id = Column(Integer, ForeignKey("beds.id"), nullable=True)
    room_id = Column(Integer, ForeignKey("rooms.id", name="contracts_room_id_fkey"), nullable=True)
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=True)               # يُملأ عند الخروج
    monthly_rent = Column(Float, nullable=False)         # قد يختلف عن سعر السرير الافتراضي
    deposit = Column(Float, default=0)                   # التأمين
    deposit_returned = Column(Boolean, default=False)
    status = Column(String(20), default="active")        # active / ended / cancelled
    notes = Column(Text, default="")
    tenant = relationship("Tenant", back_populates="contracts")
    bed = relationship("Bed", back_populates="contracts")
    room = relationship("Room", back_populates="contracts")
    planned_end = Column(Date)                           # إشعار خروج، ولا يُنهي العقد
    # العقد السابق عند النقل أو تغيير الإيجار: كل فترة لها إيجارها فلا تتغير الأشهر الماضية
    previous_id = Column(Integer, ForeignKey("contracts.id", name="contracts_previous_id_fkey"))
    previous = relationship("Contract", remote_side=[id])
    payments = relationship("Payment", back_populates="contract", order_by="Payment.id")
    charges = relationship("Charge", back_populates="contract", order_by="Charge.id")
    settlements = relationship("Settlement", back_populates="contract", order_by="Settlement.id")

    @property
    def apartment(self):
        return (self.room or self.bed.room).apartment

    @property
    def unit(self) -> str:
        """اسم ما استأجره؛ يشمل الشقة لأن رموز السراير تتكرر بين الشقق."""
        place = f"{self.room.name} (كاملة)" if self.room else self.bed.code
        return f"{self.apartment.name} · {place}"


class Payment(Base):
    __tablename__ = "payments"
    id = Column(Integer, primary_key=True)
    contract_id = Column(Integer, ForeignKey("contracts.id"), nullable=False)
    receipt_no = Column(String(30), unique=True, nullable=False)  # SKN-2026-0001
    month = Column(String(7), nullable=False)            # "2026-07"
    amount = Column(Float, nullable=False)
    method = Column(String(30), default="cash")          # cash / transfer / other
    paid_at = Column(DateTime, default=datetime.utcnow)
    notes = Column(Text, default="")
    settlement_id = Column(Integer, ForeignKey("settlements.id", name="payments_settlement_id_fkey"))
    voided_at = Column(DateTime)                         # دفعة ملغاة: تبقى في السجل ولا تُحسب
    void_reason = Column(String(200))
    contract = relationship("Contract", back_populates="payments")


class Charge(Base):
    """رسوم إضافية على المستأجر (أضرار، كهرباء)؛ المبلغ السالب خصم."""
    __tablename__ = "charges"
    id = Column(Integer, primary_key=True)
    contract_id = Column(Integer, ForeignKey("contracts.id"), nullable=False)
    settlement_id = Column(Integer, ForeignKey("settlements.id"))
    month = Column(String(7), nullable=False)
    amount = Column(Float, nullable=False)
    reason = Column(String(200), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    voided_at = Column(DateTime)
    contract = relationship("Contract", back_populates="charges")


class Settlement(Base):
    """تصفية الخروج: ما للمستأجر (تأمين وزائد) وما عليه (إيجار وأضرار)."""
    __tablename__ = "settlements"
    id = Column(Integer, primary_key=True)
    contract_id = Column(Integer, ForeignKey("contracts.id"), nullable=False)
    end_date = Column(Date, nullable=False)
    deposit = Column(Float, nullable=False)
    credit = Column(Float, nullable=False)               # مدفوع زائد
    owed = Column(Float, nullable=False)                 # إيجار ورسوم غير مدفوعة، دون الأضرار
    damages = Column(Float, nullable=False)
    damages_reason = Column(String(200), nullable=False)
    refund = Column(Float, nullable=False)               # رُدّ للمستأجر
    still_owed = Column(Float, nullable=False)           # بقي عليه
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    voided_at = Column(DateTime)
    contract = relationship("Contract", back_populates="settlements")


class ActivityLog(Base):
    __tablename__ = "activity_log"
    id = Column(Integer, primary_key=True)
    action = Column(String(300), nullable=False)          # وصف العملية بالعربي
    created_at = Column(DateTime, default=datetime.utcnow)


class AppSetting(Base):
    __tablename__ = "app_settings"
    key = Column(String(50), primary_key=True)
    value = Column(Text, nullable=False)
