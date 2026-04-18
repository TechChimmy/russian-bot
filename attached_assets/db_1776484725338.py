from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, relationship
from sqlalchemy import (
    Column, Integer, String, Float, Boolean, DateTime, Text,
    ForeignKey, BigInteger, Enum as SAEnum, func
)
import enum
from datetime import datetime


class Base(DeclarativeBase):
    pass


class UserStatus(str, enum.Enum):
    ACTIVE = "active"
    BLOCKED = "blocked"


class DepositStatus(str, enum.Enum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    PAID = "paid"


class AdminRole(str, enum.Enum):
    ADMIN = "admin"
    MODERATOR = "moderator"


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    telegram_id = Column(BigInteger, unique=True, nullable=False, index=True)
    username = Column(String(255), nullable=True)
    full_name = Column(String(500), nullable=True)
    phone = Column(String(50), nullable=True)
    language = Column(String(10), default="ru")
    registered_at = Column(DateTime, default=datetime.utcnow)
    referrer_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    ref_condition_met = Column(Boolean, default=False)
    status = Column(SAEnum(UserStatus), default=UserStatus.ACTIVE)
    # Payment details
    payment_bank = Column(String(255), nullable=True)
    payment_phone = Column(String(100), nullable=True)

    referrer = relationship("User", remote_side="User.id", backref="referrals")
    deposits = relationship("Deposit", back_populates="user")
    messages = relationship("ChatMessage", back_populates="user")


class Tariff(Base):
    __tablename__ = "tariffs"

    id = Column(Integer, primary_key=True)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    duration_days = Column(Integer, nullable=False)
    profit_percent = Column(Float, nullable=False)
    min_amount = Column(Float, nullable=False)
    max_amount = Column(Float, nullable=True)
    is_active = Column(Boolean, default=True)
    is_one_time = Column(Boolean, default=False)  # 1-day tariff
    requires_refs = Column(Boolean, default=False)
    sort_order = Column(Integer, default=0)

    deposits = relationship("Deposit", back_populates="tariff")


class Requisite(Base):
    __tablename__ = "requisites"

    id = Column(Integer, primary_key=True)
    bank_name = Column(String(255), nullable=False)
    account_number = Column(String(255), nullable=False)
    holder_name = Column(String(255), nullable=False)
    is_active = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class Deposit(Base):
    __tablename__ = "deposits"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    tariff_id = Column(Integer, ForeignKey("tariffs.id"), nullable=False)
    amount = Column(Float, nullable=False)
    check_photo_id = Column(String(500), nullable=True)  # Telegram file_id
    check_hash = Column(String(64), nullable=True)
    status = Column(SAEnum(DepositStatus), default=DepositStatus.PENDING)
    admin_comment = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    confirmed_at = Column(DateTime, nullable=True)
    payout_date = Column(DateTime, nullable=True)
    paid_at = Column(DateTime, nullable=True)
    payout_amount = Column(Float, nullable=True)
    # Investor details
    investor_full_name = Column(String(500), nullable=True)
    payout_bank = Column(String(255), nullable=True)
    payout_phone = Column(String(100), nullable=True)

    user = relationship("User", back_populates="deposits")
    tariff = relationship("Tariff", back_populates="deposits")


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    text = Column(Text, nullable=True)
    sender = Column(String(20), nullable=False)  # "user" or "bot"
    created_at = Column(DateTime, default=datetime.utcnow)
    message_type = Column(String(50), default="text")  # text, photo, etc.

    user = relationship("User", back_populates="messages")


class FAQ(Base):
    __tablename__ = "faq"

    id = Column(Integer, primary_key=True)
    question = Column(Text, nullable=False)
    answer = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Admin(Base):
    __tablename__ = "admins"

    id = Column(Integer, primary_key=True)
    telegram_id = Column(BigInteger, unique=True, nullable=False)
    name = Column(String(255), nullable=True)
    role = Column(SAEnum(AdminRole), default=AdminRole.MODERATOR)
    added_at = Column(DateTime, default=datetime.utcnow)

    logs = relationship("AdminLog", back_populates="admin")


class AdminLog(Base):
    __tablename__ = "admin_logs"

    id = Column(Integer, primary_key=True)
    admin_id = Column(Integer, ForeignKey("admins.id"), nullable=False)
    action = Column(Text, nullable=False)
    target_user_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    admin = relationship("Admin", back_populates="logs")


class Broadcast(Base):
    __tablename__ = "broadcasts"

    id = Column(Integer, primary_key=True)
    text = Column(Text, nullable=False)
    media_id = Column(String(500), nullable=True)
    media_type = Column(String(50), nullable=True)
    filter_type = Column(String(50), default="all")
    filter_tariff_id = Column(Integer, nullable=True)
    scheduled_at = Column(DateTime, nullable=True)
    sent_at = Column(DateTime, nullable=True)
    delivered_count = Column(Integer, default=0)
    error_count = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)


class Setting(Base):
    __tablename__ = "settings"

    id = Column(Integer, primary_key=True)
    key = Column(String(255), unique=True, nullable=False)
    value = Column(Text, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Database:
    def __init__(self, url: str):
        self.engine = create_async_engine(url, echo=False)
        self.session_factory = async_sessionmaker(
            self.engine, class_=AsyncSession, expire_on_commit=False
        )

    async def init(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await self._seed_defaults()

    async def _seed_defaults(self):
        async with self.session_factory() as session:
            from sqlalchemy import select

            # Check if tariffs exist
            result = await session.execute(select(Tariff))
            if not result.scalars().first():
                tariffs = [
                    Tariff(
                        name="1-дневный",
                        description="Начальный тариф. Доступен один раз для новых инвесторов.",
                        duration_days=1,
                        profit_percent=20,
                        min_amount=1000,
                        max_amount=10000,
                        is_active=True,
                        is_one_time=True,
                        requires_refs=False,
                        sort_order=1
                    ),
                    Tariff(
                        name="10-дневный",
                        description="Выгодный тариф с хорошей доходностью.",
                        duration_days=10,
                        profit_percent=50,
                        min_amount=5000,
                        max_amount=100000,
                        is_active=True,
                        is_one_time=False,
                        requires_refs=True,
                        sort_order=2
                    ),
                    Tariff(
                        name="20-дневный",
                        description="Расширенный тариф для опытных инвесторов.",
                        duration_days=20,
                        profit_percent=80,
                        min_amount=10000,
                        max_amount=500000,
                        is_active=True,
                        is_one_time=False,
                        requires_refs=True,
                        sort_order=3
                    ),
                    Tariff(
                        name="30-дневный",
                        description="Максимальный тариф без ограничений.",
                        duration_days=30,
                        profit_percent=120,
                        min_amount=20000,
                        max_amount=None,
                        is_active=True,
                        is_one_time=False,
                        requires_refs=True,
                        sort_order=4
                    ),
                ]
                session.add_all(tariffs)

            # Default settings
            defaults = {
                "director_contact": "@director",
                "timezone": "Asia/Bishkek",
                "refs_required": "5",
                "bot_name": "InvestBot",
            }
            for key, value in defaults.items():
                result = await session.execute(select(Setting).where(Setting.key == key))
                if not result.scalars().first():
                    session.add(Setting(key=key, value=value))

            await session.commit()

    def get_session(self):
        return self.session_factory()
