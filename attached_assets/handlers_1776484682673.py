import hashlib
import logging
from datetime import datetime, timedelta
from typing import Optional

from aiogram import Router, F, Dispatcher
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
)
from sqlalchemy import select, and_, func

from database.db import (
    Database, User, Tariff, Deposit, ChatMessage, FAQ,
    Admin, Setting, Requisite, DepositStatus, UserStatus, AdminRole
)
from bot.ai_service import AIService

logger = logging.getLogger(__name__)

router = Router()


class RegistrationStates(StatesGroup):
    collecting_name = State()
    collecting_payment_bank = State()
    collecting_payment_phone = State()


class DepositStates(StatesGroup):
    selecting_tariff = State()
    entering_amount = State()
    uploading_receipt = State()
    collecting_investor_name = State()
    collecting_payout_bank = State()
    collecting_payout_phone = State()


class ChatStates(StatesGroup):
    chatting = State()


def get_main_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="💰 Сделать вклад"), KeyboardButton(text="📊 Мои вклады")],
            [KeyboardButton(text="👥 Рефералы"), KeyboardButton(text="❓ Помощь")],
            [KeyboardButton(text="👤 Профиль")],
        ],
        resize_keyboard=True
    )


async def get_ai_service(config) -> AIService:
    return AIService(api_key=config.OPENAI_API_KEY, model=config.AI_MODEL)


async def get_context(db: Database, user: User) -> dict:
    async with db.get_session() as session:
        tariffs_result = await session.execute(
            select(Tariff).where(Tariff.is_active == True).order_by(Tariff.sort_order)
        )
        tariffs = tariffs_result.scalars().all()

        faq_result = await session.execute(select(FAQ))
        faqs = faq_result.scalars().all()

        director_result = await session.execute(
            select(Setting).where(Setting.key == "director_contact")
        )
        director = director_result.scalars().first()

        refs_result = await session.execute(
            select(Setting).where(Setting.key == "refs_required")
        )
        refs_setting = refs_result.scalars().first()

        refs_count_result = await session.execute(
            select(func.count(User.id)).where(User.referrer_id == user.id)
        )
        refs_count = refs_count_result.scalar() or 0

    return {
        "user_name": user.full_name or user.username or "друг",
        "ref_condition_met": user.ref_condition_met,
        "user_refs_count": refs_count,
        "refs_required": int(refs_setting.value) if refs_setting else 5,
        "director_contact": director.value if director else "@director",
        "tariffs": [
            {
                "name": t.name,
                "duration_days": t.duration_days,
                "profit_percent": t.profit_percent,
                "min_amount": t.min_amount,
                "max_amount": t.max_amount,
            }
            for t in tariffs
        ],
        "faq": [{"question": f.question, "answer": f.answer} for f in faqs],
    }


async def save_message(db: Database, user: User, text: str, sender: str):
    async with db.get_session() as session:
        msg = ChatMessage(user_id=user.id, text=text, sender=sender)
        session.add(msg)
        await session.commit()


async def get_or_create_user(db: Database, message: Message, referrer_telegram_id: Optional[int] = None) -> tuple:
    """Returns (user, is_new)"""
    async with db.get_session() as session:
        result = await session.execute(
            select(User).where(User.telegram_id == message.from_user.id)
        )
        user = result.scalars().first()

        if user:
            return user, False

        # Find referrer
        referrer = None
        if referrer_telegram_id:
            ref_result = await session.execute(
                select(User).where(User.telegram_id == referrer_telegram_id)
            )
            referrer = ref_result.scalars().first()

        user = User(
            telegram_id=message.from_user.id,
            username=message.from_user.username,
            full_name=message.from_user.full_name,
            referrer_id=referrer.id if referrer else None,
        )
        session.add(user)
        await session.flush()

        # Notify admins about new user
        await session.commit()
        await session.refresh(user)

        return user, True


async def notify_admins(bot, db: Database, text: str, parse_mode="HTML"):
    async with db.get_session() as session:
        admins_result = await session.execute(select(Admin))
        admins = admins_result.scalars().all()

    for admin in admins:
        try:
            await bot.send_message(admin.telegram_id, text, parse_mode=parse_mode)
        except Exception as e:
            logger.error(f"Failed to notify admin {admin.telegram_id}: {e}")


async def notify_admins_new_user(bot, db: Database, user: User, referrer: Optional[User]):
    ref_text = f"👤 Пригласил: @{referrer.username}" if referrer else "📌 Пришёл напрямую"
    text = (
        f"🆕 <b>Новый пользователь!</b>\n"
        f"👤 Имя: {user.full_name or 'не указано'}\n"
        f"📱 Username: @{user.username or 'нет'}\n"
        f"🆔 ID: {user.telegram_id}\n"
        f"{ref_text}"
    )
    await notify_admins(bot, db, text)


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext, db: Database, config, bot=None):
    args = message.text.split()
    referrer_id = None

    if len(args) > 1 and args[1].startswith("REF_"):
        try:
            referrer_id = int(args[1].replace("REF_", ""))
        except ValueError:
            pass

    user, is_new = await get_or_create_user(db, message, referrer_id)

    if user.status == UserStatus.BLOCKED:
        await message.answer("⛔ Доступ ограничен.")
        return

    ai = await get_ai_service(config)
    context = await get_context(db, user)

    if is_new:
        # Notify admins
        async with db.get_session() as session:
            referrer = None
            if user.referrer_id:
                ref_result = await session.execute(
                    select(User).where(User.id == user.referrer_id)
                )
                referrer = ref_result.scalars().first()
                # Update ref count and check condition
                refs_result = await session.execute(
                    select(func.count(User.id)).where(User.referrer_id == user.referrer_id)
                )
                refs_count = refs_result.scalar() or 0

                refs_setting = await session.execute(
                    select(Setting).where(Setting.key == "refs_required")
                )
                refs_req = refs_setting.scalars().first()
                required = int(refs_req.value) if refs_req else 5

                if refs_count >= required and not referrer.ref_condition_met:
                    referrer.ref_condition_met = True
                    await session.commit()
                    # Notify referrer
                    if bot:
                        await bot.send_message(
                            referrer.telegram_id,
                            f"🎉 Поздравляю! Ты выполнил реферальное условие — привлёк {required} друзей!\n"
                            f"Теперь тебе доступны все тарифы. Давай сделаем новый вклад? 💰"
                        )
                else:
                    remaining = required - refs_count
                    if bot and referrer:
                        user_name = message.from_user.first_name or "Кто-то"
                        await bot.send_message(
                            referrer.telegram_id,
                            f"👋 {user_name} пришёл по твоей ссылке! Осталось ещё {remaining}."
                        )

        if bot:
            await notify_admins_new_user(bot, db, user, referrer if user.referrer_id else None)

    welcome = await ai.get_welcome_message(
        user.full_name or user.username or "друг",
        is_new,
        context
    )

    await message.answer(welcome, reply_markup=get_main_keyboard())
    await save_message(db, user, "/start", "user")
    await save_message(db, user, welcome, "bot")

    if is_new:
        await state.set_state(ChatStates.chatting)


@router.message(F.text == "💰 Сделать вклад")
async def btn_deposit(message: Message, state: FSMContext, db: Database, config):
    async with db.get_session() as session:
        result = await session.execute(
            select(User).where(User.telegram_id == message.from_user.id)
        )
        user = result.scalars().first()

    if not user or user.status == UserStatus.BLOCKED:
        await message.answer("⛔ Доступ ограничен.")
        return

    await show_tariffs(message, state, db, user)


async def show_tariffs(message: Message, state: FSMContext, db: Database, user: User):
    async with db.get_session() as session:
        tariffs_result = await session.execute(
            select(Tariff).where(Tariff.is_active == True).order_by(Tariff.sort_order)
        )
        tariffs = tariffs_result.scalars().all()

        # Check which tariffs user already used
        used_one_time_result = await session.execute(
            select(Deposit).where(
                and_(
                    Deposit.user_id == user.id,
                    Deposit.status.in_([DepositStatus.CONFIRMED, DepositStatus.PAID])
                )
            )
        )
        user_deposits = used_one_time_result.scalars().all()

    # Check if used 1-day tariff
    used_tariff_ids = [d.tariff_id for d in user_deposits]

    keyboard = []
    available_tariffs = []

    for tariff in tariffs:
        can_use = True
        reason = ""

        if tariff.is_one_time and tariff.id in used_tariff_ids:
            can_use = False
            reason = "уже использован"
        elif tariff.requires_refs and not user.ref_condition_met:
            can_use = False
            reason = "нужно 5 рефералов"

        if can_use:
            available_tariffs.append(tariff)
            profit = tariff.min_amount * tariff.profit_percent / 100
            keyboard.append([
                InlineKeyboardButton(
                    text=f"📈 {tariff.name} | +{tariff.profit_percent}% | от {int(tariff.min_amount)} сом",
                    callback_data=f"select_tariff:{tariff.id}"
                )
            ])
        else:
            keyboard.append([
                InlineKeyboardButton(
                    text=f"🔒 {tariff.name} ({reason})",
                    callback_data=f"locked_tariff:{tariff.id}"
                )
            ])

    if not keyboard:
        await message.answer("На данный момент нет доступных тарифов. Свяжитесь с поддержкой.")
        return

    text = "📊 <b>Выберите тариф для вклада:</b>\n\n"
    for t in tariffs:
        payout = t.min_amount * (1 + t.profit_percent / 100)
        text += f"<b>{t.name}</b> — {t.duration_days} дн, +{t.profit_percent}%\n"
        text += f"   от {int(t.min_amount)} → {int(payout)} сом\n"
        if t.description:
            text += f"   <i>{t.description}</i>\n"
        text += "\n"

    await message.answer(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard))
    await state.set_state(DepositStates.selecting_tariff)


@router.callback_query(F.data.startswith("select_tariff:"))
async def select_tariff(callback: CallbackQuery, state: FSMContext, db: Database, config):
    tariff_id = int(callback.data.split(":")[1])

    async with db.get_session() as session:
        tariff_result = await session.execute(select(Tariff).where(Tariff.id == tariff_id))
        tariff = tariff_result.scalars().first()

        user_result = await session.execute(
            select(User).where(User.telegram_id == callback.from_user.id)
        )
        user = user_result.scalars().first()

    if not tariff:
        await callback.answer("Тариф не найден")
        return

    await state.update_data(tariff_id=tariff_id, tariff_name=tariff.name)

    max_text = f" до {int(tariff.max_amount)} сом" if tariff.max_amount else ""
    await callback.message.edit_text(
        f"✅ Вы выбрали: <b>{tariff.name}</b>\n\n"
        f"💰 Введите сумму вклада (от {int(tariff.min_amount)}{max_text}):",
        parse_mode="HTML"
    )
    await state.set_state(DepositStates.entering_amount)
    await callback.answer()


@router.callback_query(F.data.startswith("locked_tariff:"))
async def locked_tariff(callback: CallbackQuery, db: Database):
    async with db.get_session() as session:
        user_result = await session.execute(
            select(User).where(User.telegram_id == callback.from_user.id)
        )
        user = user_result.scalars().first()

    if not user.ref_condition_met:
        await callback.answer(
            "🔒 Для разблокировки нужно пригласить 5 друзей по реферальной ссылке!",
            show_alert=True
        )
    else:
        await callback.answer("🔒 Этот тариф недоступен", show_alert=True)


@router.message(DepositStates.entering_amount)
async def enter_amount(message: Message, state: FSMContext, db: Database, config):
    try:
        amount = float(message.text.replace(" ", "").replace(",", "."))
    except ValueError:
        await message.answer("❌ Введите корректную сумму (только цифры):")
        return

    data = await state.get_data()
    tariff_id = data.get("tariff_id")

    async with db.get_session() as session:
        tariff_result = await session.execute(select(Tariff).where(Tariff.id == tariff_id))
        tariff = tariff_result.scalars().first()

    if amount < tariff.min_amount:
        await message.answer(f"❌ Минимальная сумма: {int(tariff.min_amount)} сом")
        return

    if tariff.max_amount and amount > tariff.max_amount:
        await message.answer(f"❌ Максимальная сумма: {int(tariff.max_amount)} сом")
        return

    await state.update_data(amount=amount)

    # Get active requisite
    async with db.get_session() as session:
        req_result = await session.execute(
            select(Requisite).where(Requisite.is_active == True)
        )
        requisite = req_result.scalars().first()

    if not requisite:
        await message.answer(
            "⚠️ Реквизиты для пополнения временно недоступны. "
            "Обратитесь к администратору."
        )
        return

    payout_amount = amount * (1 + tariff.profit_percent / 100)
    payout_date = datetime.now() + timedelta(days=tariff.duration_days)

    await state.update_data(payout_amount=round(payout_amount), payout_date=payout_date)

    await message.answer(
        f"💳 <b>Реквизиты для перевода:</b>\n\n"
        f"🏦 Банк: <b>{requisite.bank_name}</b>\n"
        f"📱 Номер: <b>{requisite.account_number}</b>\n"
        f"👤 Получатель: <b>{requisite.holder_name}</b>\n\n"
        f"💰 Сумма перевода: <b>{int(amount)} сом</b>\n"
        f"📈 К выплате через {tariff.duration_days} дн: <b>{int(payout_amount)} сом</b>\n\n"
        f"📸 После перевода отправьте <b>скриншот чека</b> сюда:",
        parse_mode="HTML"
    )
    await state.set_state(DepositStates.uploading_receipt)


@router.message(DepositStates.uploading_receipt, F.photo)
async def upload_receipt(message: Message, state: FSMContext, db: Database, config, bot=None):
    photo = message.photo[-1]  # Highest quality
    file_id = photo.file_id

    # Hash based on file_unique_id to prevent duplicates
    check_hash = hashlib.md5(photo.file_unique_id.encode()).hexdigest()

    # Check for duplicate
    async with db.get_session() as session:
        dup_result = await session.execute(
            select(Deposit).where(Deposit.check_hash == check_hash)
        )
        duplicate = dup_result.scalars().first()

    if duplicate:
        await message.answer(
            "❌ Этот чек уже был использован. Пожалуйста, отправьте другой чек."
        )
        return

    await state.update_data(check_photo_id=file_id, check_hash=check_hash)

    await message.answer(
        "✅ Чек получен! Теперь мне нужны ваши данные для базы.\n\n"
        "👤 Введите ваше <b>ФИО полностью</b> (Фамилия Имя Отчество):",
        parse_mode="HTML"
    )
    await state.set_state(DepositStates.collecting_investor_name)


@router.message(DepositStates.uploading_receipt)
async def wrong_receipt_format(message: Message):
    await message.answer("❌ Пожалуйста, отправьте <b>фотографию</b> чека (скриншот).", parse_mode="HTML")


@router.message(DepositStates.collecting_investor_name)
async def collect_investor_name(message: Message, state: FSMContext):
    if len(message.text.strip()) < 5:
        await message.answer("❌ Введите полное ФИО (минимум 5 символов):")
        return

    await state.update_data(investor_full_name=message.text.strip())
    await message.answer(
        "🏦 Введите <b>название банка</b> для выплаты (например: Mbank, ЭЛКАРТ, ОсОО Банк):",
        parse_mode="HTML"
    )
    await state.set_state(DepositStates.collecting_payout_bank)


@router.message(DepositStates.collecting_payout_bank)
async def collect_payout_bank(message: Message, state: FSMContext):
    await state.update_data(payout_bank=message.text.strip())
    await message.answer(
        "📱 Введите <b>номер телефона или карты</b> для выплаты:",
        parse_mode="HTML"
    )
    await state.set_state(DepositStates.collecting_payout_phone)


@router.message(DepositStates.collecting_payout_phone)
async def collect_payout_phone(message: Message, state: FSMContext, db: Database, config, bot=None):
    data = await state.get_data()

    async with db.get_session() as session:
        user_result = await session.execute(
            select(User).where(User.telegram_id == message.from_user.id)
        )
        user = user_result.scalars().first()

        tariff_result = await session.execute(
            select(Tariff).where(Tariff.id == data["tariff_id"])
        )
        tariff = tariff_result.scalars().first()

        deposit = Deposit(
            user_id=user.id,
            tariff_id=data["tariff_id"],
            amount=data["amount"],
            check_photo_id=data["check_photo_id"],
            check_hash=data["check_hash"],
            status=DepositStatus.PENDING,
            payout_amount=data["payout_amount"],
            payout_date=data["payout_date"],
            investor_full_name=data["investor_full_name"],
            payout_bank=data["payout_bank"],
            payout_phone=message.text.strip(),
        )
        session.add(deposit)
        await session.commit()
        await session.refresh(deposit)

    await message.answer(
        "⏳ <b>Заявка на вклад принята!</b>\n\n"
        "Ваш чек отправлен на проверку администратору. "
        "После подтверждения вы получите уведомление. "
        "Обычно это занимает до 30 минут. 🕐",
        parse_mode="HTML",
        reply_markup=get_main_keyboard()
    )

    # Notify admins
    if bot:
        admins_result = None
        async with db.get_session() as session:
            admins_result = await session.execute(select(Admin))
            admins = admins_result.scalars().all()

        for admin in admins:
            try:
                keyboard = InlineKeyboardMarkup(inline_keyboard=[
                    [
                        InlineKeyboardButton(text="✅ Одобрить", callback_data=f"approve_deposit:{deposit.id}"),
                        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"reject_deposit:{deposit.id}"),
                    ]
                ])
                caption = (
                    f"💳 <b>Новый чек на проверку!</b>\n\n"
                    f"👤 {user.full_name or user.username}\n"
                    f"📋 ФИО: {data['investor_full_name']}\n"
                    f"📈 Тариф: {tariff.name}\n"
                    f"💰 Сумма: {int(data['amount'])} сом\n"
                    f"🏦 Выплата: {data['payout_bank']} / {message.text.strip()}\n"
                    f"🆔 Депозит #: {deposit.id}"
                )
                await bot.send_photo(
                    admin.telegram_id,
                    photo=data["check_photo_id"],
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=keyboard
                )
            except Exception as e:
                logger.error(f"Failed to notify admin {admin.telegram_id}: {e}")

    await state.clear()
    await save_message(db, user, f"Заявка на вклад {data['amount']} сом ({tariff.name})", "user")


@router.callback_query(F.data.startswith("approve_deposit:"))
async def approve_deposit(callback: CallbackQuery, db: Database, config, bot=None):
    deposit_id = int(callback.data.split(":")[1])

    async with db.get_session() as session:
        dep_result = await session.execute(
            select(Deposit).where(Deposit.id == deposit_id)
        )
        deposit = dep_result.scalars().first()

        if not deposit or deposit.status != DepositStatus.PENDING:
            await callback.answer("Заявка уже обработана")
            return

        deposit.status = DepositStatus.CONFIRMED
        deposit.confirmed_at = datetime.utcnow()

        user_result = await session.execute(select(User).where(User.id == deposit.user_id))
        user = user_result.scalars().first()

        tariff_result = await session.execute(select(Tariff).where(Tariff.id == deposit.tariff_id))
        tariff = tariff_result.scalars().first()

        await session.commit()

    await callback.message.edit_caption(
        callback.message.caption + "\n\n✅ <b>ОДОБРЕНО</b>",
        parse_mode="HTML"
    )

    # Send receipt to user
    payout_date = deposit.payout_date or (datetime.utcnow() + timedelta(days=tariff.duration_days))
    receipt_text = (
        f"✅ <b>Депозит подтверждён</b>\n\n"
        f"— Инвестор: {deposit.investor_full_name or user.full_name}\n"
        f"— Дата вложения: {datetime.utcnow().strftime('%d.%m.%Y')}\n"
        f"— Сумма вложения: {int(deposit.amount)} сом\n"
        f"— Тариф: {tariff.name}\n"
        f"— Дата выплаты: {payout_date.strftime('%d.%m.%Y')}\n"
        f"— Сумма к выплате: {int(deposit.payout_amount)} сом\n"
        f"— Реквизиты для выплаты: {deposit.payout_bank} / {deposit.payout_phone}\n"
        f"— Статус: Активен ✅\n\n"
        f"Ваш депозит зарегистрирован в нашей системе. "
        f"В указанную дату средства поступят на ваши реквизиты. "
        f"Спасибо что доверяете нам! 🙏"
    )

    if bot:
        await bot.send_message(user.telegram_id, receipt_text, parse_mode="HTML")

    await callback.answer("✅ Депозит одобрен, пользователь уведомлён")


@router.callback_query(F.data.startswith("reject_deposit:"))
async def reject_deposit_prompt(callback: CallbackQuery, state: FSMContext):
    deposit_id = int(callback.data.split(":")[1])
    await state.update_data(rejecting_deposit_id=deposit_id)
    await callback.message.reply(
        f"❌ Введите причину отклонения депозита #{deposit_id}:"
    )
    await callback.answer()


@router.message(F.text == "📊 Мои вклады")
async def my_deposits(message: Message, db: Database):
    async with db.get_session() as session:
        user_result = await session.execute(
            select(User).where(User.telegram_id == message.from_user.id)
        )
        user = user_result.scalars().first()

        if not user:
            await message.answer("Пожалуйста, сначала запустите /start")
            return

        deps_result = await session.execute(
            select(Deposit, Tariff)
            .join(Tariff, Deposit.tariff_id == Tariff.id)
            .where(Deposit.user_id == user.id)
            .order_by(Deposit.created_at.desc())
            .limit(10)
        )
        deposits = deps_result.all()

    if not deposits:
        await message.answer(
            "У вас пока нет вкладов.\n\nНажмите 💰 <b>Сделать вклад</b> чтобы начать!",
            parse_mode="HTML"
        )
        return

    status_emoji = {
        DepositStatus.PENDING: "⏳",
        DepositStatus.CONFIRMED: "✅",
        DepositStatus.REJECTED: "❌",
        DepositStatus.PAID: "💸",
    }

    text = "📊 <b>Ваши вклады:</b>\n\n"
    for dep, tariff in deposits:
        emoji = status_emoji.get(dep.status, "❓")
        text += f"{emoji} <b>{tariff.name}</b> — {int(dep.amount)} сом\n"
        text += f"   Дата: {dep.created_at.strftime('%d.%m.%Y')}\n"
        if dep.status == DepositStatus.CONFIRMED and dep.payout_date:
            text += f"   Выплата: {dep.payout_date.strftime('%d.%m.%Y')} ({int(dep.payout_amount)} сом)\n"
        if dep.status == DepositStatus.REJECTED and dep.admin_comment:
            text += f"   Причина: {dep.admin_comment}\n"
        text += "\n"

    await message.answer(text, parse_mode="HTML")


@router.message(F.text == "👥 Рефералы")
async def referrals(message: Message, db: Database, config):
    async with db.get_session() as session:
        user_result = await session.execute(
            select(User).where(User.telegram_id == message.from_user.id)
        )
        user = user_result.scalars().first()

        if not user:
            await message.answer("Сначала запустите /start")
            return

        refs_result = await session.execute(
            select(User).where(User.referrer_id == user.id)
        )
        refs = refs_result.scalars().all()

        req_result = await session.execute(
            select(Setting).where(Setting.key == "refs_required")
        )
        req_setting = req_result.scalars().first()
        required = int(req_setting.value) if req_setting else 5

    ref_link = f"https://t.me/{(await message.bot.get_me()).username}?start=REF_{message.from_user.id}"
    refs_count = len(refs)

    text = f"👥 <b>Реферальная программа</b>\n\n"
    text += f"🔗 Твоя ссылка:\n<code>{ref_link}</code>\n\n"
    text += f"👤 Приглашено: <b>{refs_count}</b> из {required}\n"

    if user.ref_condition_met:
        text += "✅ Условие выполнено! Все тарифы открыты.\n"
    else:
        text += f"🔒 Ещё нужно: <b>{required - refs_count}</b> человек\n"
        text += "После выполнения откроются все тарифы!\n"

    if refs:
        text += "\n<b>Твои рефералы:</b>\n"
        for ref in refs[:10]:
            name = ref.full_name or ref.username or "Аноним"
            text += f"• {name} ({ref.registered_at.strftime('%d.%m')})\n"

    await message.answer(text, parse_mode="HTML")


@router.message(F.text == "👤 Профиль")
async def profile(message: Message, db: Database):
    async with db.get_session() as session:
        user_result = await session.execute(
            select(User).where(User.telegram_id == message.from_user.id)
        )
        user = user_result.scalars().first()

        deps_result = await session.execute(
            select(func.count(Deposit.id)).where(
                and_(
                    Deposit.user_id == user.id,
                    Deposit.status == DepositStatus.CONFIRMED
                )
            )
        )
        active_count = deps_result.scalar() or 0

    text = (
        f"👤 <b>Профиль</b>\n\n"
        f"Имя: {user.full_name or 'не указано'}\n"
        f"Username: @{user.username or 'нет'}\n"
        f"Регистрация: {user.registered_at.strftime('%d.%m.%Y')}\n"
        f"Активных вкладов: {active_count}\n"
        f"Реф. условие: {'✅ Выполнено' if user.ref_condition_met else '❌ Не выполнено'}\n"
    )

    await message.answer(text, parse_mode="HTML")


@router.message(F.text == "❓ Помощь")
async def help_cmd(message: Message, db: Database, config):
    async with db.get_session() as session:
        faq_result = await session.execute(select(FAQ).limit(5))
        faqs = faq_result.scalars().all()

        director_result = await session.execute(
            select(Setting).where(Setting.key == "director_contact")
        )
        director = director_result.scalars().first()

    text = "❓ <b>Часто задаваемые вопросы:</b>\n\n"

    if faqs:
        for faq in faqs:
            text += f"<b>Q: {faq.question}</b>\nA: {faq.answer}\n\n"
    else:
        text += "FAQ пока не заполнен.\n\n"

    director_contact = director.value if director else "@director"
    text += f"По другим вопросам: {director_contact}"

    await message.answer(text, parse_mode="HTML")


@router.message(ChatStates.chatting)
@router.message(F.text & ~F.text.startswith("/"))
async def ai_chat(message: Message, state: FSMContext, db: Database, config):
    async with db.get_session() as session:
        user_result = await session.execute(
            select(User).where(User.telegram_id == message.from_user.id)
        )
        user = user_result.scalars().first()

        if not user:
            await message.answer("Пожалуйста, сначала запустите /start")
            return

        if user.status == UserStatus.BLOCKED:
            await message.answer("⛔ Доступ ограничен.")
            return

        # Get last 10 messages for context
        msgs_result = await session.execute(
            select(ChatMessage)
            .where(ChatMessage.user_id == user.id)
            .order_by(ChatMessage.created_at.desc())
            .limit(10)
        )
        recent_msgs = list(reversed(msgs_result.scalars().all()))

    context = await get_context(db, user)

    # Build message history
    ai_messages = []
    for msg in recent_msgs:
        role = "user" if msg.sender == "user" else "assistant"
        if msg.text:
            ai_messages.append({"role": role, "content": msg.text})

    ai_messages.append({"role": "user", "content": message.text})

    # Save user message
    await save_message(db, user, message.text, "user")

    # Get AI response
    ai = await get_ai_service(config)
    response = await ai.get_response(ai_messages, context)

    await message.answer(response)
    await save_message(db, user, response, "bot")


def register_handlers(dp: Dispatcher):
    dp.include_router(router)
