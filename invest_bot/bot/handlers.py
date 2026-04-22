import asyncio
import hashlib
import logging
import re
from datetime import datetime, timedelta
from typing import Optional

from aiogram import Router, F, Dispatcher, Bot
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardRemove
)
from sqlalchemy import select, and_, func

from database.db import (
    Database, User, Tariff, Deposit, ChatMessage, FAQ,
    Admin, Setting, Requisite, DepositStatus, UserStatus, AdminRole
)
from bot.ai_service import AIService
from bot.i18n import t, detect_language

logger = logging.getLogger(__name__)

router = Router()

DEPOSIT_KEYWORDS = [
    # Русские — прямые
    "хочу вложить", "хочу инвестировать", "хочу сделать вклад",
    "готов вложить", "готова вложить", "как вложить", "как сделать вклад",
    "начать вкладывать", "вложить деньги", "сделать вклад", "начать инвестировать",
    "хочу попробовать", "готов попробовать", "готова попробовать",
    "давай оформим", "хочу начать", "давай попробуем", "оформим",
    "начнём", "начнем", "вложу", "инвестирую", "попробую",
    # Кыргызские — прямые
    "салым салгым", "инвестициялагым", "салым жасагым", "кантип салуу керек",
    "кантип баштоо", "салым салам", "инвестициялайм",
    "кантип инвестиция", "салым жасайм",
    # Кыргызские с "депозит"
    "депозит кылалы", "депозит кылам", "депозит кылгым", "депозит жасайм",
    "депозит жасайлы", "депозит салгым", "депозит салам",
    "депозит жасалы", "депозит ачалы",
]

# Слова подтверждения (да/согласен) — используются в контексте
AFFIRMATIVE_KEYWORDS = [
    # Русские (только однозначные)
    "да", "давай", "согласен", "согласна", "поехали", "хочу попробовать",
    "ну давай", "конечно давай", "давай попробуем", "ок начнём", "ок начнем",
    # Кыргызские
    "ооба", "макул", "жарайт", "кеттик", "болот",
    "макулмун", "ооба макул", "жарайт макул",
]

# Сильные сигналы что ИИ конкретно зовёт сейчас оформить вклад
BOT_DEPOSIT_PHRASES = [
    "оформим", "попробуем", "начнём", "начнем", "оформляем",
    "давай начнём", "давай оформим", "выбери тариф", "показать тариф",
    "кеттик", "баштайлыбы", "тариф тандап", "тандайсыңбы", "баштайлы",
]

# Фразы в ответе ИИ означающие что он обещал показать тарифы прямо сейчас
AI_SHOW_TARIFFS_PHRASES = [
    "сейчас покажу", "покажу варианты", "покажу тариф",
    "азыр көрсөтөм", "тарифтерди көрсөтөм", "варианттарды көрсөтөм",
    "вот смотри 👇", "смотри 👇", "карап көр 👇", "мынакей 👇",
]


class DepositStates(StatesGroup):
    selecting_tariff = State()
    entering_amount = State()
    uploading_receipt = State()
    collecting_investor_name = State()
    collecting_payout_bank = State()
    collecting_payout_phone = State()


class RequisitesStates(StatesGroup):
    waiting_phone = State()
    waiting_bank = State()
    waiting_fio = State()
    confirming = State()


class ChatStates(StatesGroup):
    chatting = State()


# Триггеры намерения сменить/добавить реквизиты
REQUISITES_KEYWORDS = [
    # Русские
    "поменять реквизит", "сменить реквизит", "новые реквизит", "обновить реквизит",
    "изменить реквизит", "поменять номер", "сменить номер", "сменить карту",
    "поменять карту", "новый номер", "другой номер", "другие реквизит",
    "указать реквизит", "записать реквизит", "сохранить реквизит",
    # Кыргызские
    "реквизит өзгөрт", "реквизит озгорт", "реквизиттерди өзгөрт", "реквизиттерди озгорт",
    "жаңы реквизит", "жаны реквизит", "башка реквизит", "номер алмаштыр",
    "номер өзгөрт", "номер озгорт", "башка номер", "жаңы номер", "жаны номер",
    "карта алмаштыр", "башка карта",
]


REQ_CHANGE_VERBS = ["озгорт", "өзгөрт", "смен", "помен", "обнов", "изменит", "изменить",
                    "алмаштыр", "башка", "жаны", "жаңы", "новые", "новый", "другие", "другой",
                    "указат", "записат", "сохран", "правил", "корректир"]
REQ_NOUNS = ["реквизит", "номер", "карт", "счет", "счёт", "банк", "телефон"]


def detect_requisites_intent(text: str) -> bool:
    if not text:
        return False
    low = text.lower()
    if any(kw in low for kw in REQUISITES_KEYWORDS):
        return True
    has_noun = any(n in low for n in REQ_NOUNS)
    has_verb = any(v in low for v in REQ_CHANGE_VERBS)
    return has_noun and has_verb


def normalize_phone(text: str) -> Optional[str]:
    """Принимает любой ввод, возвращает +996 XXX XX XX XX или None если не валидно."""
    if not text:
        return None
    digits = re.sub(r"\D", "", text)
    # +996707777777 -> 996707777777
    if digits.startswith("996") and len(digits) == 12:
        nat = digits[3:]
    elif digits.startswith("0") and len(digits) == 10:
        nat = digits[1:]
    elif len(digits) == 9:
        nat = digits
    else:
        return None
    if len(nat) != 9 or not nat.isdigit():
        return None
    # формат: +996 XXX XX XX XX
    return f"+996 {nat[0:3]} {nat[3:5]} {nat[5:7]} {nat[7:9]}"


FIO_ALLOWED_CHARS = re.compile(r"^[А-Яа-яЁёӨөҮүҢңA-Za-z\-\s]+$")


def validate_fio(text: str) -> Optional[str]:
    """Возвращает нормализованное ФИО (Title Case) или None."""
    if not text:
        return None
    cleaned = " ".join(text.strip().split())
    if not FIO_ALLOWED_CHARS.match(cleaned):
        return None
    parts = [p for p in cleaned.split(" ") if p]
    if len(parts) < 2:
        return None
    if any(len(p) < 3 for p in parts):
        return None
    return " ".join(p.capitalize() for p in parts)


class AdminStates(StatesGroup):
    entering_reject_reason = State()


def detect_deposit_intent(user_text: str, last_bot_text: str = "") -> bool:
    """Определяет намерение сделать вклад.
    
    Срабатывает если:
    - Пользователь прямо говорит о вкладе (прямые ключевые слова)
    - ИИ только что позвал к вкладу, а пользователь согласился
    """
    user_lower = user_text.lower().strip()
    bot_lower = last_bot_text.lower()

    # Прямое намерение вложить
    if any(kw in user_lower for kw in DEPOSIT_KEYWORDS):
        return True

    # Контекстное: ИИ говорил о вкладе/тарифе + пользователь подтверждает
    bot_invited = any(phrase in bot_lower for phrase in BOT_DEPOSIT_PHRASES)
    user_affirms = any(kw in user_lower for kw in AFFIRMATIVE_KEYWORDS)

    return bot_invited and user_affirms


async def simulate_typing(bot: Bot, chat_id: int, text: str):
    """Имитирует реалистичное время набора сообщения."""
    delay = min(max(len(text) / 35, 1.2), 8.0)
    elapsed = 0.0
    while elapsed < delay:
        await bot.send_chat_action(chat_id, "typing")
        chunk = min(4.5, delay - elapsed)
        await asyncio.sleep(chunk)
        elapsed += chunk


def get_ai_service() -> AIService:
    return AIService()


async def get_context(db: Database, user: User, bot=None) -> dict:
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

        deposits_result = await session.execute(
            select(Deposit).where(Deposit.user_id == user.id).order_by(Deposit.created_at.desc()).limit(5)
        )
        all_deposits = deposits_result.scalars().all()
        deposit_count = len(all_deposits)

        # Все вклады юзера (для определения какие one-time тарифы уже использованы)
        all_user_deposits_result = await session.execute(
            select(Deposit).where(Deposit.user_id == user.id)
        )
        all_user_deposits = all_user_deposits_result.scalars().all()
        used_tariff_ids = {d.tariff_id for d in all_user_deposits if str(d.status.value if hasattr(d.status, 'value') else d.status) in ("pending", "confirmed", "paid")}

        # Активные реквизиты для перевода
        from database.db import Requisite
        req_result = await session.execute(
            select(Requisite).where(Requisite.is_active == True)
        )
        active_requisites = req_result.scalars().all()

    # Формируем подробную историю вкладов для ИИ — с датами и статусом выплаты
    from datetime import datetime as _dt
    _now = _dt.utcnow()
    deposit_summary_parts = []
    for d in all_deposits:
        st = str(d.status.value if hasattr(d.status, 'value') else d.status)
        amt = int(d.amount)
        payout_amt = int(d.payout_amount or 0)
        created = d.created_at.strftime('%d.%m.%Y') if d.created_at else '?'
        if st == "pending":
            deposit_summary_parts.append(
                f"вклад #{d.id}: {amt} сом, создан {created} — ⏳ ОЖИДАЕТ ПРОВЕРКИ АДМИНОМ. ВЫПЛАТЫ ЕЩЁ НЕ БЫЛО."
            )
        elif st == "rejected":
            deposit_summary_parts.append(
                f"вклад #{d.id}: {amt} сом, создан {created} — ❌ ОТКЛОНЁН. ВЫПЛАТЫ НЕ БУДЕТ."
            )
        elif st == "confirmed":
            pd = d.payout_date.strftime('%d.%m.%Y') if d.payout_date else '?'
            if d.payout_date and d.payout_date <= _now:
                deposit_summary_parts.append(
                    f"вклад #{d.id}: {amt} сом → к выплате {payout_amt} сом, дата выплаты {pd} — ✅ АКТИВЕН, СРОК ПОДОШЁЛ, но админ ещё НЕ отметил выплату как отправленную (paid_at пустой). Скажи: 'передаю директору, он перепроверит и переведёт в течение дня'."
                )
            else:
                deposit_summary_parts.append(
                    f"вклад #{d.id}: {amt} сом → к выплате {payout_amt} сом, дата выплаты {pd} — ✅ АКТИВЕН, ЕЩЁ НЕ ВРЕМЯ. Никаких выплат пока не было."
                )
        elif st == "paid":
            paid = d.paid_at.strftime('%d.%m.%Y') if d.paid_at else '?'
            deposit_summary_parts.append(
                f"вклад #{d.id}: {amt} сом → 💸 ВЫПЛАЧЕНО {payout_amt} сом {paid} (это уже произошло, можно подтверждать клиенту)."
            )
        else:
            deposit_summary_parts.append(f"вклад #{d.id}: {amt} сом — {st}")
    deposit_summary = " || ".join(deposit_summary_parts) if deposit_summary_parts else "нет вкладов"

    ref_link = ""
    if bot is not None:
        try:
            bot_info = await bot.get_me()
            ref_link = f"https://t.me/{bot_info.username}?start=REF_{user.telegram_id}"
        except Exception:
            ref_link = ""

    return {
        "user_name": user.full_name or user.username or "друг",
        "user_payment_phone": user.payment_phone or "",
        "user_payment_bank": user.payment_bank or "",
        "user_full_name": user.full_name or "",
        "ref_condition_met": user.ref_condition_met,
        "user_refs_count": refs_count,
        "refs_required": int(refs_setting.value) if refs_setting else 5,
        "director_contact": director.value if director else "@director",
        "has_deposits": deposit_count > 0,
        "deposit_summary": deposit_summary,
        "ref_link": ref_link,
        "tariffs": [
            {
                "name": t.name,
                "duration_days": t.duration_days,
                "profit_percent": t.profit_percent,
                "min_amount": t.min_amount,
                "max_amount": t.max_amount,
                "is_one_time": bool(t.is_one_time),
                "already_used": t.id in used_tariff_ids,
                "requires_refs": bool(t.requires_refs),
            }
            for t in tariffs
        ],
        "faq": [{"question": f.question, "answer": f.answer} for f in faqs],
        "requisites": [
            {"bank": r.bank_name, "account": r.account_number, "holder": r.holder_name}
            for r in active_requisites
        ],
    }


async def save_message(db: Database, user: User, text: str, sender: str):
    async with db.get_session() as session:
        msg = ChatMessage(user_id=user.id, text=text, sender=sender)
        session.add(msg)
        await session.commit()


async def get_or_create_user(
    db: Database, message: Message, referrer_telegram_id: Optional[int] = None
) -> tuple:
    async with db.get_session() as session:
        result = await session.execute(
            select(User).where(User.telegram_id == message.from_user.id)
        )
        user = result.scalars().first()

        if user:
            return user, False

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
    if referrer:
        ref_handle = f"@{referrer.username}" if referrer.username else (referrer.full_name or f"id={referrer.telegram_id}")
        ref_text = f"👤 Пригласил: {ref_handle}"
    else:
        ref_text = "📌 Пришёл напрямую"
    text = (
        f"🆕 <b>Новый пользователь!</b>\n"
        f"👤 Имя: {user.full_name or 'не указано'}\n"
        f"📱 Username: @{user.username or 'нет'}\n"
        f"🆔 ID: {user.telegram_id}\n"
        f"{ref_text}"
    )
    await notify_admins(bot, db, text)


async def is_admin_tg(db: Database, telegram_id: int) -> bool:
    async with db.get_session() as session:
        r = await session.execute(select(Admin).where(Admin.telegram_id == telegram_id))
        return r.scalars().first() is not None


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
        await message.answer("⛔ Доступ ограничен.", reply_markup=ReplyKeyboardRemove())
        return

    context = await get_context(db, user, message.bot)

    if is_new:
        async with db.get_session() as session:
            referrer = None
            if user.referrer_id:
                ref_result = await session.execute(
                    select(User).where(User.id == user.referrer_id)
                )
                referrer = ref_result.scalars().first()
                refs_result = await session.execute(
                    select(func.count(User.id)).where(User.referrer_id == user.referrer_id)
                )
                refs_count = refs_result.scalar() or 0

                refs_setting_r = await session.execute(
                    select(Setting).where(Setting.key == "refs_required")
                )
                refs_req = refs_setting_r.scalars().first()
                required = int(refs_req.value) if refs_req else 5

                if refs_count >= required and not referrer.ref_condition_met:
                    referrer.ref_condition_met = True
                    await session.commit()
                    if bot:
                        await bot.send_message(
                            referrer.telegram_id,
                            f"слушай, {referrer.full_name or 'друг'}, ты выполнил условие — {required} человек пришло! 🎉 теперь все тарифы открыты, давай вложимся нормально"
                        )
                else:
                    remaining = required - refs_count
                    if bot and referrer:
                        user_name = message.from_user.first_name or "Кто-то"
                        await bot.send_message(
                            referrer.telegram_id,
                            f"👋 {user_name} пришёл по твоей ссылке! осталось {remaining}"
                        )

        if bot:
            await notify_admins_new_user(bot, db, user, referrer if user.referrer_id else None)

    ai = get_ai_service()
    await simulate_typing(message.bot, message.chat.id, "приветствие")

    welcome = await ai.get_welcome_message(
        user.full_name or user.username or "друг",
        is_new,
        context
    )

    await simulate_typing(message.bot, message.chat.id, welcome)
    await message.answer(welcome, reply_markup=ReplyKeyboardRemove())
    await save_message(db, user, "/start", "user")
    await save_message(db, user, welcome, "bot")
    await state.set_state(ChatStates.chatting)


@router.message(Command("deposit"))
async def cmd_deposit(message: Message, state: FSMContext, db: Database):
    async with db.get_session() as session:
        result = await session.execute(
            select(User).where(User.telegram_id == message.from_user.id)
        )
        user = result.scalars().first()

    if not user or user.status == UserStatus.BLOCKED:
        await message.answer("⛔ Доступ ограничен.")
        return

    await show_tariffs(message, state, db, user)


@router.message(Command("referral"))
async def cmd_referral(message: Message, db: Database):
    await show_referral_info(message, db)


@router.message(Command("profile"))
async def cmd_profile(message: Message, db: Database):
    await show_profile(message, db)


@router.message(Command("deposits"))
@router.message(Command("my_deposits"))
async def cmd_deposits(message: Message, db: Database):
    await show_my_deposits(message, db)


@router.message(Command("menu"))
async def cmd_menu(message: Message, state: FSMContext, db: Database):
    await state.set_state(ChatStates.chatting)
    text = (
        "📋 <b>Меню</b>\n\n"
        "/deposit — сделать новый вклад\n"
        "/my_deposits — мои вклады и выплаты\n"
        "/profile — мой профиль\n"
        "/referral — реферальная ссылка\n"
        "/help — как это работает\n\n"
        "А вообще просто пиши сюда — я помогу 🙂"
    )
    await message.answer(text, parse_mode="HTML")


@router.message(Command("help"))
async def cmd_help(message: Message, state: FSMContext, db: Database):
    await state.set_state(ChatStates.chatting)
    text = (
        "💡 <b>Как всё работает</b>\n\n"
        "1. Выбираешь тариф и переводишь сумму на наши реквизиты\n"
        "2. Присылаешь сюда скрин чека о переводе\n"
        "3. Админ подтверждает — вклад активируется\n"
        "4. По окончании срока тарифа выплата приходит "
        "<b>автоматически</b> на твои сохранённые реквизиты "
        "(банк + номер телефона). Никаких заявок на вывод писать не нужно\n\n"
        "Чтобы поменять реквизиты — напиши «поменять реквизиты».\n"
        "Чтобы пригласить друзей — /referral\n"
        "Все вопросы — пиши прямо сюда, я отвечу 🙂"
    )
    await message.answer(text, parse_mode="HTML")


async def show_referral_info(message: Message, db: Database):
    async with db.get_session() as session:
        user_result = await session.execute(
            select(User).where(User.telegram_id == message.from_user.id)
        )
        user = user_result.scalars().first()

        if not user:
            await message.answer("сначала напиши /start")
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

    bot_info = await message.bot.get_me()
    ref_link = f"https://t.me/{bot_info.username}?start=REF_{message.from_user.id}"
    refs_count = len(refs)

    if user.ref_condition_met:
        status_text = "✅ условие выполнено, все тарифы открыты"
    else:
        status_text = f"ещё нужно {required - refs_count} человек"

    text = (
        f"твоя реферальная ссылка:\n<code>{ref_link}</code>\n\n"
        f"приглашено: {refs_count} из {required}\n"
        f"{status_text}"
    )

    if refs:
        text += "\n\nкто пришёл:\n"
        for ref in refs[:10]:
            name = ref.full_name or ref.username or "аноним"
            text += f"• {name}\n"

    await message.answer(text, parse_mode="HTML")


async def show_profile(message: Message, db: Database):
    async with db.get_session() as session:
        user_result = await session.execute(
            select(User).where(User.telegram_id == message.from_user.id)
        )
        user = user_result.scalars().first()

        if not user:
            await message.answer("сначала напиши /start")
            return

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
        f"имя: {user.full_name or 'не указано'}\n"
        f"username: @{user.username or 'нет'}\n"
        f"с нами с: {user.registered_at.strftime('%d.%m.%Y')}\n"
        f"активных вкладов: {active_count}\n"
        f"реф. условие: {'✅ выполнено' if user.ref_condition_met else '❌ не выполнено'}"
    )

    await message.answer(text)


async def show_my_deposits(message: Message, db: Database):
    async with db.get_session() as session:
        user_result = await session.execute(
            select(User).where(User.telegram_id == message.from_user.id)
        )
        user = user_result.scalars().first()

        if not user:
            await message.answer("сначала напиши /start")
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
        await message.answer("вкладов пока нет — хочешь начать?")
        return

    status_emoji = {
        DepositStatus.PENDING: "⏳",
        DepositStatus.CONFIRMED: "✅",
        DepositStatus.REJECTED: "❌",
        DepositStatus.PAID: "💸",
    }

    text = "твои вклады:\n\n"
    for dep, tariff in deposits:
        emoji = status_emoji.get(dep.status, "❓")
        text += f"{emoji} {tariff.name} — {int(dep.amount)} сом\n"
        text += f"   дата: {dep.created_at.strftime('%d.%m.%Y')}\n"
        if dep.status == DepositStatus.CONFIRMED and dep.payout_date:
            text += f"   выплата: {dep.payout_date.strftime('%d.%m.%Y')} ({int(dep.payout_amount)} сом)\n"
        if dep.status == DepositStatus.REJECTED and dep.admin_comment:
            text += f"   причина: {dep.admin_comment}\n"
        text += "\n"

    await message.answer(text)


async def show_tariffs(message: Message, state: FSMContext, db: Database, user: User):
    async with db.get_session() as session:
        tariffs_result = await session.execute(
            select(Tariff).where(Tariff.is_active == True).order_by(Tariff.sort_order)
        )
        tariffs = tariffs_result.scalars().all()

        used_result = await session.execute(
            select(Deposit).where(
                and_(
                    Deposit.user_id == user.id,
                    Deposit.status.in_([DepositStatus.CONFIRMED, DepositStatus.PAID])
                )
            )
        )
        user_deposits = used_result.scalars().all()

    used_tariff_ids = [d.tariff_id for d in user_deposits]
    keyboard = []

    lang = user.language or "ru"
    for tariff in tariffs:
        if tariff.is_one_time and tariff.id in used_tariff_ids:
            keyboard.append([InlineKeyboardButton(
                text=t("tariff_used", lang, name=tariff.name),
                callback_data=f"locked_tariff:{tariff.id}"
            )])
        elif tariff.requires_refs and not user.ref_condition_met:
            keyboard.append([InlineKeyboardButton(
                text=t("tariff_locked_refs", lang, name=tariff.name),
                callback_data=f"locked_tariff:{tariff.id}"
            )])
        else:
            payout_example = int(tariff.min_amount * (1 + tariff.profit_percent / 100))
            keyboard.append([InlineKeyboardButton(
                text=f"📈 {tariff.name} | +{tariff.profit_percent}% | {int(tariff.min_amount)} → {payout_example} сом",
                callback_data=f"select_tariff:{tariff.id}"
            )])

    if not keyboard:
        msg = t("no_tariffs", lang)
        await message.answer(msg)
        await save_message(db, user, msg, "bot")
        return

    title = t("tariffs_title", lang)
    await message.answer(
        title,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard)
    )
    await save_message(db, user, title, "bot")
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

    lang = (user.language if user else "ru") or "ru"

    if not tariff:
        await callback.answer(t("tariff_not_found", lang))
        return

    await state.update_data(tariff_id=tariff_id, tariff_name=tariff.name)

    max_text = f" - {int(tariff.max_amount)}" if tariff.max_amount else ""
    text = t("tariff_chosen", lang, name=tariff.name, min_amount=int(tariff.min_amount), max_text=max_text)
    await callback.message.edit_text(text, parse_mode="HTML")
    if user:
        await save_message(db, user, text, "bot")
    await state.set_state(DepositStates.entering_amount)
    await callback.answer()


@router.callback_query(F.data.startswith("locked_tariff:"))
async def locked_tariff(callback: CallbackQuery, db: Database):
    async with db.get_session() as session:
        user_result = await session.execute(
            select(User).where(User.telegram_id == callback.from_user.id)
        )
        user = user_result.scalars().first()

    if not user:
        await callback.answer(t("start_first", "ru"), show_alert=True)
        return

    lang = user.language or "ru"
    if not user.ref_condition_met:
        await callback.answer(t("locked_alert_refs", lang), show_alert=True)
    else:
        await callback.answer(t("locked_alert_other", lang), show_alert=True)


@router.message(DepositStates.entering_amount)
async def enter_amount(message: Message, state: FSMContext, db: Database, config):
    async with db.get_session() as session:
        user_result = await session.execute(
            select(User).where(User.telegram_id == message.from_user.id)
        )
        user = user_result.scalars().first()
    lang = (user.language if user else "ru") or "ru"

    if not message.text:
        await message.answer(t("amount_invalid", lang))
        return
    try:
        amount = float(message.text.replace(" ", "").replace(",", "."))
    except ValueError:
        await message.answer(t("amount_invalid", lang))
        return

    if amount <= 0:
        await message.answer(t("amount_zero", lang))
        return

    data = await state.get_data()
    tariff_id = data.get("tariff_id")
    if not tariff_id:
        await message.answer(t("session_lost", lang))
        await state.clear()
        return

    async with db.get_session() as session:
        tariff_result = await session.execute(select(Tariff).where(Tariff.id == tariff_id))
        tariff = tariff_result.scalars().first()

    if not tariff:
        await message.answer(t("tariff_not_found", lang))
        await state.clear()
        return

    if amount < tariff.min_amount:
        await message.answer(t("amount_min", lang, min_amount=int(tariff.min_amount)))
        return

    if tariff.max_amount and amount > tariff.max_amount:
        await message.answer(t("amount_max", lang, max_amount=int(tariff.max_amount)))
        return

    await state.update_data(amount=amount)

    async with db.get_session() as session:
        req_result = await session.execute(
            select(Requisite).where(Requisite.is_active == True)
        )
        requisite = req_result.scalars().first()

    if not requisite:
        await message.answer(t("no_requisites", lang))
        return

    payout_amount = amount * (1 + tariff.profit_percent / 100)
    payout_date = datetime.now() + timedelta(days=tariff.duration_days)

    await state.update_data(payout_amount=round(payout_amount), payout_date=payout_date)

    pay_text = t(
        "payment_instructions", lang,
        amount=int(amount),
        bank=requisite.bank_name,
        account=requisite.account_number,
        holder=requisite.holder_name,
        days=tariff.duration_days,
        payout=int(payout_amount),
    )
    await message.answer(pay_text, parse_mode="HTML")
    if user:
        await save_message(db, user, pay_text, "bot")
    await state.set_state(DepositStates.uploading_receipt)


async def _ai_step_reply(message: Message, db: Database, user: User, system_hint: str) -> str:
    """Генерирует живой ответ ИИ для шагов вклада."""
    ai = get_ai_service()
    context = await get_context(db, user, message.bot)
    msgs = [{"role": "user", "content": f"[СИСТЕМНАЯ ПОДСКАЗКА ДЛЯ ТЕБЯ, НЕ ДЛЯ ПОЛЬЗОВАТЕЛЯ: {system_hint}]\n\nПользователь написал: {message.text}"}]
    typing_task = asyncio.create_task(_keep_typing(message.bot, message.chat.id, 12))
    try:
        resp = await ai.get_response(msgs, context, max_tokens=200)
    finally:
        typing_task.cancel()
    await asyncio.sleep(min(len(resp) / 60, 2.0))
    return resp


@router.message(DepositStates.uploading_receipt, F.photo)
async def upload_receipt(message: Message, state: FSMContext, db: Database, config, bot=None):
    photo = message.photo[-1]
    file_id = photo.file_id
    check_hash = hashlib.md5(photo.file_unique_id.encode()).hexdigest()

    async with db.get_session() as session:
        dup_result = await session.execute(
            select(Deposit).where(Deposit.check_hash == check_hash)
        )
        duplicate = dup_result.scalars().first()

    if duplicate:
        async with db.get_session() as session:
            user_result = await session.execute(select(User).where(User.telegram_id == message.from_user.id))
            user = user_result.scalars().first()
        resp = await _ai_step_reply(message, db, user,
            "пользователь отправил чек который уже использовался ранее. Скажи что этот чек уже есть в системе и попроси другой. Коротко и живо.")
        await message.answer(resp)
        return

    await state.update_data(check_photo_id=file_id, check_hash=check_hash)
    await message.answer("чек получила ✅\n\nнапиши своё полное ФИО (для базы):")
    await state.set_state(DepositStates.collecting_investor_name)


@router.message(DepositStates.uploading_receipt)
async def wrong_receipt_format(message: Message, state: FSMContext, db: Database, config):
    """Пользователь написал текст вместо фото — ИИ объясняет живо."""
    async with db.get_session() as session:
        user_result = await session.execute(select(User).where(User.telegram_id == message.from_user.id))
        user = user_result.scalars().first()
    if not user:
        await message.answer("напиши /start")
        return
    resp = await _ai_step_reply(message, db, user,
        "пользователь должен отправить ФОТО (скриншот) чека о переводе денег, но вместо этого написал текст. "
        "Объясни ему живо и дружелюбно что нужна именно фотография. "
        "Если он написал что-то на кыргызском языке или не понимает — объясни на том же языке. "
        "Не повторяй одно и то же — скажи иначе если он уже написал 'не понимаю'.")
    await message.answer(resp)


@router.message(F.photo)
async def freeform_receipt_photo(message: Message, state: FSMContext, db: Database, config, bot=None):
    """Универсальный обработчик чека: ловит фото в любом состоянии (когда юзер общается через ИИ)."""
    async with db.get_session() as session:
        user_result = await session.execute(select(User).where(User.telegram_id == message.from_user.id))
        user = user_result.scalars().first()
    if not user:
        await message.answer("напиши /start чтобы начать")
        return
    if user.status == UserStatus.BLOCKED:
        await message.answer("⛔ доступ ограничен")
        return

    photo = message.photo[-1]
    file_id = photo.file_id
    check_hash = hashlib.md5(photo.file_unique_id.encode()).hexdigest()

    # Проверка дубликата
    async with db.get_session() as session:
        dup_result = await session.execute(
            select(Deposit).where(Deposit.check_hash == check_hash)
        )
        dup = dup_result.scalars().first()
    if dup:
        warn = "хм, этот чек уже был у нас в системе 🤔 проверь, может скрин не тот? пришли свежий скриншот именно твоего перевода"
        await message.answer(warn)
        await save_message(db, user, "[прислал фото-чек]", "user")
        await save_message(db, user, warn, "bot")
        return

    # Сохранить в историю что пользователь прислал чек
    await save_message(db, user, "[прислал фото-чек на проверку]", "user")

    # Достаём последние сообщения для контекста админу
    async with db.get_session() as session:
        msgs_result = await session.execute(
            select(ChatMessage)
            .where(ChatMessage.user_id == user.id)
            .order_by(ChatMessage.created_at.desc())
            .limit(10)
        )
        recent = list(reversed(msgs_result.scalars().all()))

    history_lines = []
    for m in recent:
        if not m.text:
            continue
        # Пропускаем внутренние системные маркеры
        stripped = m.text.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            continue
        prefix = "👤" if m.sender == "user" else "🤖"
        # Однострочно, чтобы каптион оставался компактным
        txt = " ".join(stripped.split())[:140]
        history_lines.append(f"{prefix} {txt}")
    # Оставляем только последние 6 чистых сообщений
    history_lines = history_lines[-6:]
    history_block = "\n".join(history_lines) if history_lines else "(нет переписки)"

    handle = f"@{user.username}" if user.username else (user.full_name or f"id={user.telegram_id}")
    caption = (
        f"📸 <b>Чек от пользователя</b>\n"
        f"👤 {handle}\n"
        f"🆔 {user.telegram_id}\n"
        f"hash: <code>{check_hash[:12]}</code>\n\n"
        f"<b>Последние сообщения:</b>\n{history_block}\n\n"
        f"⚠️ Создать вклад вручную в админ-панели по этому чеку"
    )
    if len(caption) > 1024:
        caption = caption[:1020] + "..."

    if bot:
        async with db.get_session() as session:
            admins_result = await session.execute(select(Admin))
            admins = admins_result.scalars().all()
        for admin in admins:
            try:
                await bot.send_photo(admin.telegram_id, photo=file_id, caption=caption, parse_mode="HTML")
            except Exception as e:
                logger.error(f"Failed to forward receipt to admin {admin.telegram_id}: {e}")

    ack = "получила чек 👍 передаю на проверку, через пару минут вернусь с подтверждением 🙏"
    await message.answer(ack)
    await save_message(db, user, ack, "bot")
    await save_message(db, user,
        "[чек передан админу на проверку. ждём подтверждения. НЕ говори 'пришли скрин' — он уже прислал. Если человек спрашивает что дальше — скажи 'жду подтверждения от проверки, скоро будет']",
        "bot")


@router.message(DepositStates.collecting_investor_name)
async def collect_investor_name(message: Message, state: FSMContext, db: Database, config):
    text = message.text.strip() if message.text else ""
    if len(text) < 5:
        async with db.get_session() as session:
            user_result = await session.execute(select(User).where(User.telegram_id == message.from_user.id))
            user = user_result.scalars().first()
        resp = await _ai_step_reply(message, db, user,
            "пользователь должен написать своё полное ФИО (минимум имя и фамилия), но написал слишком мало. "
            "Попроси полное ФИО коротко и живо.")
        await message.answer(resp)
        return

    await state.update_data(investor_full_name=text)
    await message.answer("какой банк для выплаты? (например: Mbank, ЭЛКАРТ):")
    await state.set_state(DepositStates.collecting_payout_bank)


@router.message(DepositStates.collecting_payout_bank)
async def collect_payout_bank(message: Message, state: FSMContext):
    await state.update_data(payout_bank=message.text.strip() if message.text else "")
    await message.answer("и номер телефона или карты для выплаты:")
    await state.set_state(DepositStates.collecting_payout_phone)


@router.message(DepositStates.collecting_payout_phone)
async def collect_payout_phone(message: Message, state: FSMContext, db: Database, config, bot=None):
    data = await state.get_data()

    required_keys = ("tariff_id", "amount", "check_photo_id", "check_hash", "payout_amount", "payout_date", "investor_full_name", "payout_bank")
    if not all(k in data for k in required_keys):
        await message.answer("сессия сброшена (видимо бот перезагрузился). напиши /deposit чтобы начать заново 🙂")
        await state.clear()
        return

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
            payout_phone=message.text.strip() if message.text else "",
        )
        session.add(deposit)
        await session.commit()
        await session.refresh(deposit)

    completion_msg = (
        "всё, заявка отправлена ⏳\n\n"
        "администратор проверит чек, обычно это до 30 минут. "
        "как подтвердят — сразу напишу тебе 🙂"
    )
    await message.answer(completion_msg)
    # Сразу сбрасываем FSM чтобы следующее сообщение не попало в этот обработчик
    await state.set_state(ChatStates.chatting)
    # Сохраняем в историю чата чтобы ИИ знал что произошло
    await save_message(db, user, f"[вклад оформлен: {int(data['amount'])} сом, тариф {tariff.name}, ожидает подтверждения]", "bot")

    if bot:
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

    await save_message(db, user, f"заявка на вклад {data['amount']} сом ({tariff.name})", "user")


@router.callback_query(F.data.startswith("approve_deposit:"))
async def approve_deposit(callback: CallbackQuery, db: Database, config, bot=None):
    if not await is_admin_tg(db, callback.from_user.id):
        await callback.answer("⛔ только для админов", show_alert=True)
        return

    deposit_id = int(callback.data.split(":")[1])

    async with db.get_session() as session:
        dep_result = await session.execute(
            select(Deposit).where(Deposit.id == deposit_id)
        )
        deposit = dep_result.scalars().first()

        if not deposit:
            await callback.answer("заявка не найдена")
            return

        if deposit.status != DepositStatus.PENDING:
            await callback.answer("заявка уже обработана")
            return

        deposit.status = DepositStatus.CONFIRMED
        deposit.confirmed_at = datetime.utcnow()

        user_result = await session.execute(select(User).where(User.id == deposit.user_id))
        user = user_result.scalars().first()

        tariff_result = await session.execute(select(Tariff).where(Tariff.id == deposit.tariff_id))
        tariff = tariff_result.scalars().first()

        await session.commit()

    # Caption у TG max 1024 символа — добавляем коротко и обрезаем при необходимости
    new_caption = (callback.message.caption or "") + "\n\n✅ ОДОБРЕНО"
    if len(new_caption) > 1024:
        new_caption = new_caption[:1020] + "..."
    try:
        await callback.message.edit_caption(new_caption, parse_mode="HTML")
    except Exception as e:
        logger.error(f"edit_caption failed: {e}")

    payout_date = deposit.payout_date or (datetime.utcnow() + timedelta(days=tariff.duration_days))
    receipt_text = (
        f"✅ <b>Депозит подтверждён</b>\n\n"
        f"— Инвестор: {deposit.investor_full_name or user.full_name}\n"
        f"— Дата вложения: {datetime.utcnow().strftime('%d.%m.%Y')}\n"
        f"— Сумма вложения: {int(deposit.amount)} сом\n"
        f"— Тариф: {tariff.name}\n"
        f"— Дата выплаты: {payout_date.strftime('%d.%m.%Y')}\n"
        f"— Сумма к выплате: {int(deposit.payout_amount or 0)} сом\n"
        f"— Реквизиты: {deposit.payout_bank or '—'} / {deposit.payout_phone or '—'}\n"
        f"— Статус: Активен ✅\n\n"
        f"в указанную дату средства поступят на твои реквизиты 🙏"
    )

    if bot:
        try:
            await bot.send_message(user.telegram_id, receipt_text, parse_mode="HTML")
        except Exception as e:
            logger.error(f"notify user failed: {e}")

    if user:
        try:
            await save_message(db, user, receipt_text, "bot")
            await save_message(
                db, user,
                f"[вклад #{deposit.id} ПОДТВЕРЖДЁН администратором, статус: активен. сумма {int(deposit.amount)} сом, к выплате {int(deposit.payout_amount or 0)} сом, дата выплаты {payout_date.strftime('%d.%m.%Y')}. больше НЕ говори что проверяешь — вклад уже одобрен]",
                "bot"
            )
        except Exception as e:
            logger.error(f"save approval to history failed: {e}")

    await callback.answer("✅ одобрено, пользователь уведомлён")


@router.callback_query(F.data.startswith("reject_deposit:"))
async def reject_deposit_prompt(callback: CallbackQuery, state: FSMContext, db: Database):
    if not await is_admin_tg(db, callback.from_user.id):
        await callback.answer("⛔ только для админов", show_alert=True)
        return
    deposit_id = int(callback.data.split(":")[1])
    await state.update_data(rejecting_deposit_id=deposit_id)
    await state.set_state(AdminStates.entering_reject_reason)
    await callback.message.reply(f"введи причину отклонения депозита #{deposit_id} (или /cancel):")
    await callback.answer()


@router.message(AdminStates.entering_reject_reason)
async def process_reject_reason(message: Message, state: FSMContext, db: Database, bot=None):
    if not await is_admin_tg(db, message.from_user.id):
        await state.clear()
        return
    data = await state.get_data()
    deposit_id = data.get("rejecting_deposit_id")
    reason = (message.text or "").strip()
    await state.clear()

    if not deposit_id:
        await message.answer("сессия сброшена")
        return

    async with db.get_session() as session:
        dep_result = await session.execute(select(Deposit).where(Deposit.id == deposit_id))
        deposit = dep_result.scalars().first()
        if not deposit:
            await message.answer("заявка не найдена")
            return
        if deposit.status != DepositStatus.PENDING:
            await message.answer("заявка уже обработана")
            return
        deposit.status = DepositStatus.REJECTED
        deposit.admin_comment = reason
        user_result = await session.execute(select(User).where(User.id == deposit.user_id))
        user = user_result.scalars().first()
        await session.commit()

    if bot and user:
        try:
            txt = f"❌ <b>Чек не прошёл проверку</b>\n\nПричина: {reason or 'не указана'}\n\nЕсли есть вопросы — пиши, разберёмся 🙂"
            await bot.send_message(user.telegram_id, txt, parse_mode="HTML")
        except Exception as e:
            logger.error(f"notify reject failed: {e}")

    if user:
        try:
            await save_message(db, user, txt if 'txt' in locals() else f"чек #{deposit_id} отклонён", "bot")
            await save_message(
                db, user,
                f"[вклад #{deposit_id} ОТКЛОНЁН администратором, причина: {reason or 'не указана'}. больше НЕ говори что проверяешь — вклад уже отклонён]",
                "bot"
            )
        except Exception as e:
            logger.error(f"save reject to history failed: {e}")

    await message.answer(f"❌ депозит #{deposit_id} отклонён, пользователь уведомлён")


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    cur = await state.get_state()
    await state.clear()
    if cur:
        await message.answer("отменено 🙂 напиши что нужно дальше")
    else:
        await message.answer("нечего отменять")


async def _start_requisites_flow(message: Message, state: FSMContext, db: Database, user: User, prefix_msg: str = ""):
    """Запускает чёткий пошаговый сбор реквизитов с валидацией."""
    intro = (
        (prefix_msg + "\n\n" if prefix_msg else "") +
        "Давай аккуратно запишем реквизиты для выплаты 🙂\n\n"
        "1️⃣ Напиши номер телефона для зачисления (формат: +996 707 77 77 77, можно просто 0707777777 — я сама отформатирую)"
    )
    await message.answer(intro)
    await save_message(db, user, intro, "bot")
    await state.set_state(RequisitesStates.waiting_phone)


@router.message(RequisitesStates.waiting_phone)
async def req_collect_phone(message: Message, state: FSMContext, db: Database):
    async with db.get_session() as session:
        user_result = await session.execute(select(User).where(User.telegram_id == message.from_user.id))
        user = user_result.scalars().first()
    if not user:
        await state.clear()
        return
    text = (message.text or "").strip()
    if text.lower() in ("/cancel", "отмена", "отменить"):
        await state.clear()
        await message.answer("ок, отменила. напиши когда будешь готов 🙂")
        await save_message(db, user, "ок, отменила. напиши когда будешь готов 🙂", "bot")
        await state.set_state(ChatStates.chatting)
        return
    phone = normalize_phone(text)
    if not phone:
        warn = "хм, номер не распознала 🤔 нужен кыргызстанский формат: +996 707 77 77 77 или 0707777777. напиши ещё раз пожалуйста"
        await message.answer(warn)
        await save_message(db, user, text, "user")
        await save_message(db, user, warn, "bot")
        return
    await save_message(db, user, text, "user")
    await state.update_data(req_phone=phone)
    ask = f"записала: {phone} 👍\n\n2️⃣ Какой банк? (Mbank, ЭЛКАРТ, Optima, Demir, О!Деньги, Балансы и т.д.)"
    await message.answer(ask)
    await save_message(db, user, ask, "bot")
    await state.set_state(RequisitesStates.waiting_bank)


@router.message(RequisitesStates.waiting_bank)
async def req_collect_bank(message: Message, state: FSMContext, db: Database):
    async with db.get_session() as session:
        user_result = await session.execute(select(User).where(User.telegram_id == message.from_user.id))
        user = user_result.scalars().first()
    if not user:
        await state.clear()
        return
    text = (message.text or "").strip()
    if text.lower() in ("/cancel", "отмена", "отменить"):
        await state.clear()
        await message.answer("ок, отменила")
        await state.set_state(ChatStates.chatting)
        return
    if len(text) < 2 or len(text) > 50:
        warn = "напиши название банка одним словом — например Mbank, ЭЛКАРТ, Optima"
        await message.answer(warn)
        await save_message(db, user, text, "user")
        await save_message(db, user, warn, "bot")
        return
    await save_message(db, user, text, "user")
    bank = text.strip()
    await state.update_data(req_bank=bank)

    # Если ФИО уже валидное — сразу подтверждение, иначе спросим
    existing_fio = validate_fio(user.full_name or "")
    if existing_fio:
        await state.update_data(req_fio=existing_fio)
        await _show_requisites_confirm(message, state, db, user)
    else:
        ask = "3️⃣ Напиши полное ФИО (Имя Фамилия — минимум два слова, например: Айдана Турсунова)"
        await message.answer(ask)
        await save_message(db, user, ask, "bot")
        await state.set_state(RequisitesStates.waiting_fio)


@router.message(RequisitesStates.waiting_fio)
async def req_collect_fio(message: Message, state: FSMContext, db: Database):
    async with db.get_session() as session:
        user_result = await session.execute(select(User).where(User.telegram_id == message.from_user.id))
        user = user_result.scalars().first()
    if not user:
        await state.clear()
        return
    text = (message.text or "").strip()
    if text.lower() in ("/cancel", "отмена", "отменить"):
        await state.clear()
        await message.answer("ок, отменила")
        await state.set_state(ChatStates.chatting)
        return
    fio = validate_fio(text)
    if not fio:
        warn = ("ФИО должно быть минимум из двух слов, каждое не короче 3 букв, без цифр. "
                "Например: Айдана Турсунова. Попробуй ещё раз 🙂")
        await message.answer(warn)
        await save_message(db, user, text, "user")
        await save_message(db, user, warn, "bot")
        return
    await save_message(db, user, text, "user")
    await state.update_data(req_fio=fio)
    await _show_requisites_confirm(message, state, db, user)


async def _show_requisites_confirm(message: Message, state: FSMContext, db: Database, user: User):
    data = await state.get_data()
    summary = (
        "📋 Проверь, всё ли верно:\n\n"
        f"👤 ФИО: <b>{data['req_fio']}</b>\n"
        f"🏦 Банк: <b>{data['req_bank']}</b>\n"
        f"📱 Номер: <b>{data['req_phone']}</b>\n\n"
        "Если всё ок — напиши <b>да</b> (или «подтверждаю», «макул», «ооба»).\n"
        "Если надо переделать — напиши <b>нет</b> (или «отмена»)."
    )
    await message.answer(summary, parse_mode="HTML")
    await save_message(db, user, summary, "bot")
    await state.set_state(RequisitesStates.confirming)


CONFIRM_WORDS = {"да", "ок", "окей", "подтверждаю", "верно", "ага", "yes", "макул", "ооба", "туура", "жакшы"}
DECLINE_WORDS = {"нет", "не", "отмена", "отменить", "переделать", "no", "жок", "туура эмес", "башка"}


@router.message(RequisitesStates.confirming)
async def req_confirm(message: Message, state: FSMContext, db: Database, bot=None):
    async with db.get_session() as session:
        user_result = await session.execute(select(User).where(User.telegram_id == message.from_user.id))
        user = user_result.scalars().first()
    if not user:
        await state.clear()
        return
    text = (message.text or "").strip().lower()
    await save_message(db, user, message.text or "", "user")

    if any(w in text for w in DECLINE_WORDS):
        await state.clear()
        msg = "ок, ничего не сохранила. Напиши «поменять реквизиты» когда захочешь начать заново 🙂"
        await message.answer(msg)
        await save_message(db, user, msg, "bot")
        await state.set_state(ChatStates.chatting)
        return

    if not any(w in text for w in CONFIRM_WORDS):
        warn = "не поняла — напиши «да» чтобы подтвердить или «нет» чтобы отменить"
        await message.answer(warn)
        await save_message(db, user, warn, "bot")
        return

    data = await state.get_data()
    phone = data.get("req_phone")
    bank = data.get("req_bank")
    fio = data.get("req_fio")

    async with db.get_session() as session:
        u_result = await session.execute(select(User).where(User.id == user.id))
        u = u_result.scalars().first()
        u.payment_phone = phone
        u.payment_bank = bank
        if fio:
            u.full_name = fio
        await session.commit()

    done = (
        "✅ Всё сохранено! Теперь все выплаты будут приходить сюда:\n\n"
        f"👤 {fio}\n🏦 {bank}\n📱 {phone}"
    )
    await message.answer(done)
    await save_message(db, user, done, "bot")
    await save_message(db, user,
        f"[РЕКВИЗИТЫ ОБНОВЛЕНЫ И СОХРАНЕНЫ В БАЗЕ: ФИО={fio}, банк={bank}, тел={phone}. Используй эти данные при ответах]",
        "bot"
    )

    if bot:
        try:
            handle = f"@{user.username}" if user.username else (user.full_name or f"id={user.telegram_id}")
            admin_text = (
                f"🔄 <b>Обновлены реквизиты</b>\n"
                f"👤 {handle} (id={user.telegram_id})\n"
                f"ФИО: {fio}\n🏦 Банк: {bank}\n📱 {phone}"
            )
            await notify_admins(bot, db, admin_text)
        except Exception as e:
            logger.error(f"notify admins about requisites update failed: {e}")

    await state.set_state(ChatStates.chatting)


@router.message(ChatStates.chatting)
@router.message(F.text & ~F.text.startswith("/"))
async def ai_chat(message: Message, state: FSMContext, db: Database, config):
    # Skip if in deposit FSM states or requisites FSM
    current_state = await state.get_state()
    blocked_states = [s.state for s in [
        DepositStates.entering_amount,
        DepositStates.uploading_receipt,
        DepositStates.collecting_investor_name,
        DepositStates.collecting_payout_bank,
        DepositStates.collecting_payout_phone,
        RequisitesStates.waiting_phone,
        RequisitesStates.waiting_bank,
        RequisitesStates.waiting_fio,
        RequisitesStates.confirming,
    ]]
    if current_state in blocked_states:
        return

    # Триггер: смена реквизитов
    text = (message.text or "")
    if detect_requisites_intent(text):
        async with db.get_session() as session:
            ur = await session.execute(select(User).where(User.telegram_id == message.from_user.id))
            u = ur.scalars().first()
        if u and u.status != UserStatus.BLOCKED:
            await save_message(db, u, text, "user")
            await _start_requisites_flow(message, state, db, u, "Конечно, поменяем 👍")
            return

    async with db.get_session() as session:
        user_result = await session.execute(
            select(User).where(User.telegram_id == message.from_user.id)
        )
        user = user_result.scalars().first()

        if not user:
            await message.answer("напиши /start чтобы начать")
            return

        if user.status == UserStatus.BLOCKED:
            await message.answer("⛔ доступ ограничен")
            return

        msgs_result = await session.execute(
            select(ChatMessage)
            .where(ChatMessage.user_id == user.id)
            .order_by(ChatMessage.created_at.desc())
            .limit(12)
        )
        recent_msgs = list(reversed(msgs_result.scalars().all()))

    context = await get_context(db, user, message.bot)

    # Найти последнее сообщение бота для контекстной детекции
    last_bot_text = ""
    for msg in reversed(recent_msgs):
        if msg.sender == "bot" and msg.text:
            last_bot_text = msg.text
            break

    # Разделяем системные маркеры от обычных сообщений.
    # Маркеры в [квадратных скобках] — это РЕАЛЬНЫЕ события (одобрение/отказ/выплата),
    # их НЕЛЬЗЯ скармливать Gemini как "предыдущие реплики ассистента", иначе
    # модель копирует формат и выдумывает события.
    ai_messages = []
    system_events = []
    for msg in recent_msgs:
        if not msg.text:
            continue
        stripped = msg.text.strip()
        is_marker = stripped.startswith("[") and stripped.endswith("]")
        if is_marker:
            system_events.append(stripped[1:-1].strip())
            continue
        role = "user" if msg.sender == "user" else "assistant"
        ai_messages.append({"role": role, "content": msg.text})

    # Передаём события в context, чтобы они вшились в системный промт
    if system_events:
        context["system_events"] = system_events[-8:]

    ai_messages.append({"role": "user", "content": message.text})
    await save_message(db, user, message.text, "user")

    detected_lang = detect_language(message.text or "")
    if detected_lang and detected_lang != user.language:
        async with db.get_session() as session:
            await session.execute(
                User.__table__.update().where(User.id == user.id).values(language=detected_lang)
            )
            await session.commit()
        user.language = detected_lang

    ai = get_ai_service()

    # Typing simulation while waiting for AI
    typing_task = asyncio.create_task(
        _keep_typing(message.bot, message.chat.id, duration=15)
    )

    try:
        response = await ai.get_response(ai_messages, context)
    finally:
        typing_task.cancel()

    # Realistic pause before sending
    extra_delay = min(max(len(response) / 50, 0.5), 3.0)
    await asyncio.sleep(extra_delay)

    await message.answer(response)
    await save_message(db, user, response, "bot")
    await state.set_state(ChatStates.chatting)

    # Реальная эскалация админам по триггерам жалоб/вопросов требующих человека
    try:
        await _maybe_escalate_to_admins(message, db, user, recent_msgs)
    except Exception as e:
        logger.error(f"escalation failed: {e}")


ESCALATION_TRIGGERS = [
    # русские жалобы / тревога
    "обман", "мошенник", "развод", "кидала", "верните", "не пришли",
    "не пришло", "не получил", "где деньги", "где мои", "не вернули",
    "жалоб", "директор", "руководств", "связ", "позвон", "помогите",
    "пожалуйста помоги", "срочно", "уже неделя", "уже месяц",
    "обещали", "обманули", "не отвечает", "что происходит", "разберит",
    "полиц", "суд", "прокурату",
    # кыргызские
    "алдады", "алдаганбы", "алдамчы", "акча кана", "акчам кана",
    "акчаны кайтар", "тушкон жок", "келбеди", "келген жок", "директор",
    "жардам", "тез", "убада", "укуктук", "милиция", "сот",
]


def _has_escalation_trigger(text: str) -> bool:
    if not text:
        return False
    t = text.lower()
    return any(trig in t for trig in ESCALATION_TRIGGERS)


async def _maybe_escalate_to_admins(message: Message, db: Database, user: User, recent_msgs):
    """Если в сообщении пользователя есть тревожные слова — реально уведомить админов."""
    user_text = message.text or ""
    if not _has_escalation_trigger(user_text):
        return

    # Анти-спам: не чаще 1 раза в 30 минут на пользователя
    from datetime import datetime as _dt, timedelta as _td
    if not hasattr(_maybe_escalate_to_admins, "_last_alert"):
        _maybe_escalate_to_admins._last_alert = {}
    last = _maybe_escalate_to_admins._last_alert.get(user.id)
    if last and (_dt.utcnow() - last) < _td(minutes=30):
        return
    _maybe_escalate_to_admins._last_alert[user.id] = _dt.utcnow()

    # Собираем последние 8 чистых сообщений (без [маркеров])
    history_lines = []
    for m in recent_msgs[-12:]:
        if not m.text:
            continue
        s = m.text.strip()
        if s.startswith("[") and s.endswith("]"):
            continue
        prefix = "👤" if m.sender == "user" else "🤖"
        history_lines.append(f"{prefix} {' '.join(s.split())[:160]}")
    history_lines.append(f"👤 {' '.join(user_text.split())[:160]}")
    history_block = "\n".join(history_lines[-8:]) if history_lines else "(пусто)"

    handle = f"@{user.username}" if user.username else (user.full_name or f"id={user.telegram_id}")
    alert = (
        f"🚨 <b>Юзер требует внимания</b>\n"
        f"👤 {handle}\n"
        f"🆔 <code>{user.telegram_id}</code>\n"
        f"💬 Триггер: <i>{user_text[:200]}</i>\n\n"
        f"<b>Последние сообщения:</b>\n{history_block}\n\n"
        f"Открой чат с пользователем и ответь напрямую."
    )
    await notify_admins(message.bot, db, alert)


async def _keep_typing(bot: Bot, chat_id: int, duration: float = 15):
    """Держит индикатор печати пока ИИ думает."""
    try:
        elapsed = 0.0
        while elapsed < duration:
            await bot.send_chat_action(chat_id, "typing")
            await asyncio.sleep(4.5)
            elapsed += 4.5
    except asyncio.CancelledError:
        pass


def register_handlers(dp: Dispatcher):
    dp.include_router(router)
