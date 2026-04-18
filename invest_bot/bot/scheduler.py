import logging
from datetime import datetime, timedelta
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select, and_, func
import pytz
import os
import shutil

from database.db import (
    Database, User, Deposit, Setting, Admin,
    DepositStatus, UserStatus, Tariff, Broadcast
)
from bot.ai_service import AIService

logger = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, bot, db: Database, config):
        self.bot = bot
        self.db = db
        self.config = config
        self.tz = pytz.timezone(config.TIMEZONE)
        self.scheduler = AsyncIOScheduler(timezone=self.tz)

    def start(self):
        self.scheduler.add_job(
            self.send_squeeze_messages,
            CronTrigger(hour=9, minute=0, timezone=self.tz),
            id="squeeze_morning"
        )
        self.scheduler.add_job(
            self.send_squeeze_messages,
            CronTrigger(hour=19, minute=0, timezone=self.tz),
            id="squeeze_evening"
        )
        self.scheduler.add_job(
            self.check_expired_deposits,
            CronTrigger(minute=0, timezone=self.tz),
            id="check_deposits"
        )
        self.scheduler.add_job(
            self.daily_backup,
            CronTrigger(hour=3, minute=0, timezone=self.tz),
            id="daily_backup"
        )
        self.scheduler.add_job(
            self.send_scheduled_broadcasts,
            CronTrigger(minute="*", timezone=self.tz),
            id="broadcasts"
        )
        self.scheduler.start()
        logger.info("Scheduler started")

    def shutdown(self):
        self.scheduler.shutdown()

    async def get_ai_service(self) -> AIService:
        return AIService(
            api_key=self.config.OPENAI_API_KEY,
            model=self.config.AI_MODEL
        )

    async def send_squeeze_messages(self):
        logger.info("Sending squeeze messages...")
        ai = await self.get_ai_service()

        async with self.db.get_session() as session:
            no_deposit_subq = select(Deposit.user_id).distinct()
            users_no_deposit = await session.execute(
                select(User).where(
                    and_(
                        User.status == UserStatus.ACTIVE,
                        User.id.not_in(no_deposit_subq)
                    )
                )
            )
            users_no_deposit_list = users_no_deposit.scalars().all()

            one_day_paid = await session.execute(
                select(User).join(Deposit, Deposit.user_id == User.id).join(
                    Tariff, Deposit.tariff_id == Tariff.id
                ).where(
                    and_(
                        Deposit.status == DepositStatus.PAID,
                        Tariff.is_one_time == True,
                        User.ref_condition_met == False,
                        User.status == UserStatus.ACTIVE
                    )
                )
            )
            users_no_ref = one_day_paid.scalars().all()

        for user in users_no_deposit_list:
            try:
                msg = await ai.generate_squeeze_message({
                    "situation": "registered_no_deposit",
                    "user_name": user.full_name or user.username or "друг",
                })
                await self.bot.send_message(user.telegram_id, msg)
            except Exception as e:
                if "blocked" in str(e).lower() or "deactivated" in str(e).lower():
                    await self._notify_admin_user_blocked(user)
                logger.error(f"Squeeze error for user {user.telegram_id}: {e}")

        for user in users_no_ref:
            try:
                msg = await ai.generate_squeeze_message({
                    "situation": "no_ref_condition",
                    "user_name": user.full_name or user.username or "друг",
                })
                await self.bot.send_message(user.telegram_id, msg)
            except Exception as e:
                logger.error(f"Squeeze ref error for user {user.telegram_id}: {e}")

    async def check_expired_deposits(self):
        logger.info("Checking expired deposits...")

        async with self.db.get_session() as session:
            now = datetime.utcnow()
            expired = await session.execute(
                select(Deposit, User, Tariff)
                .join(User, Deposit.user_id == User.id)
                .join(Tariff, Deposit.tariff_id == Tariff.id)
                .where(
                    and_(
                        Deposit.status == DepositStatus.CONFIRMED,
                        Deposit.payout_date <= now
                    )
                )
            )
            expired_list = expired.all()

        for deposit, user, tariff in expired_list:
            try:
                text = (
                    f"⏰ <b>Срок тарифа истёк!</b>\n\n"
                    f"👤 Пользователь: {user.full_name or user.username}\n"
                    f"📈 Тариф: {tariff.name}\n"
                    f"💰 Сумма к выплате: {int(deposit.payout_amount)} сом\n"
                    f"🏦 Реквизиты: {deposit.payout_bank} / {deposit.payout_phone}\n"
                    f"🆔 Депозит #: {deposit.id}\n\n"
                    f"Нажмите 'Выплачено' в панели."
                )

                from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
                keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="✅ Выплачено", callback_data=f"mark_paid:{deposit.id}")
                ]])

                async with self.db.get_session() as session:
                    admins_result = await session.execute(select(Admin))
                    admins = admins_result.scalars().all()

                for admin in admins:
                    try:
                        await self.bot.send_message(
                            admin.telegram_id, text,
                            parse_mode="HTML", reply_markup=keyboard
                        )
                    except Exception:
                        pass
            except Exception as e:
                logger.error(f"Error checking deposit {deposit.id}: {e}")

    async def _notify_admin_user_blocked(self, user: User):
        text = (
            f"🚫 <b>Пользователь заблокировал бота</b>\n\n"
            f"👤 {user.full_name or 'нет имени'}\n"
            f"📱 @{user.username or 'нет'}\n"
            f"🆔 {user.telegram_id}"
        )
        async with self.db.get_session() as session:
            admins_result = await session.execute(select(Admin))
            admins = admins_result.scalars().all()
        for admin in admins:
            try:
                await self.bot.send_message(admin.telegram_id, text, parse_mode="HTML")
            except Exception:
                pass

    async def send_scheduled_broadcasts(self):
        now = datetime.utcnow()

        async with self.db.get_session() as session:
            bc_result = await session.execute(
                select(Broadcast).where(
                    and_(
                        Broadcast.sent_at.is_(None),
                        Broadcast.scheduled_at <= now
                    )
                )
            )
            broadcasts = bc_result.scalars().all()

        for broadcast in broadcasts:
            await self._send_broadcast(broadcast)

    async def _send_broadcast(self, broadcast):
        async with self.db.get_session() as session:
            query = select(User).where(User.status == UserStatus.ACTIVE)

            if broadcast.filter_type == "active":
                active_ids = select(Deposit.user_id).where(
                    Deposit.status == DepositStatus.CONFIRMED
                ).distinct()
                query = query.where(User.id.in_(active_ids))
            elif broadcast.filter_type == "inactive":
                active_ids = select(Deposit.user_id).where(
                    Deposit.status == DepositStatus.CONFIRMED
                ).distinct()
                query = query.where(User.id.not_in(active_ids))

            users_result = await session.execute(query)
            users = users_result.scalars().all()

        delivered = 0
        errors = 0

        for user in users:
            try:
                if broadcast.media_id and broadcast.media_type == "photo":
                    await self.bot.send_photo(
                        user.telegram_id,
                        photo=broadcast.media_id,
                        caption=broadcast.text
                    )
                elif broadcast.media_id and broadcast.media_type == "video":
                    await self.bot.send_video(
                        user.telegram_id,
                        video=broadcast.media_id,
                        caption=broadcast.text
                    )
                else:
                    await self.bot.send_message(user.telegram_id, broadcast.text)
                delivered += 1
            except Exception:
                errors += 1

        async with self.db.get_session() as session:
            from sqlalchemy import update
            await session.execute(
                update(Broadcast)
                .where(Broadcast.id == broadcast.id)
                .values(sent_at=datetime.utcnow(), delivered_count=delivered, error_count=errors)
            )
            await session.commit()

    async def daily_backup(self):
        backup_dir = self.config.BACKUP_DIR
        os.makedirs(backup_dir, exist_ok=True)

        date_str = datetime.now(self.tz).strftime("%Y%m%d_%H%M%S")
        backup_path = os.path.join(backup_dir, f"backup_{date_str}.db")

        try:
            if os.path.exists("invest_bot.db"):
                shutil.copy2("invest_bot.db", backup_path)
                logger.info(f"Backup created: {backup_path}")

                backups = sorted(
                    [f for f in os.listdir(backup_dir) if f.startswith("backup_")]
                )
                if len(backups) > 30:
                    for old_backup in backups[:-30]:
                        os.remove(os.path.join(backup_dir, old_backup))
        except Exception as e:
            logger.error(f"Backup error: {e}")
            async with self.db.get_session() as session:
                admins_result = await session.execute(select(Admin))
                admins = admins_result.scalars().all()
            for admin in admins:
                try:
                    await self.bot.send_message(
                        admin.telegram_id,
                        f"⚠️ Ошибка резервного копирования: {e}"
                    )
                except Exception:
                    pass
