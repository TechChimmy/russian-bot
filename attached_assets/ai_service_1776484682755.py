import httpx
import json
import logging
from typing import List, Dict, Optional

logger = logging.getLogger(__name__)


class AIService:
    def __init__(self, api_key: str, model: str = "gpt-4o"):
        self.api_key = api_key
        self.model = model
        self.base_url = "https://api.openai.com/v1/chat/completions"

    def _get_system_prompt(self, context: dict) -> str:
        faq_text = ""
        if context.get("faq"):
            faq_text = "\n\nЧАСТО ЗАДАВАЕМЫЕ ВОПРОСЫ:\n"
            for item in context["faq"]:
                faq_text += f"Q: {item['question']}\nA: {item['answer']}\n\n"

        tariffs_text = ""
        if context.get("tariffs"):
            tariffs_text = "\n\nДОСТУПНЫЕ ТАРИФЫ:\n"
            for t in context["tariffs"]:
                tariffs_text += (
                    f"- {t['name']}: {t['duration_days']} дней, "
                    f"доходность {t['profit_percent']}%, "
                    f"мин. сумма {t['min_amount']} сом"
                )
                if t.get("max_amount"):
                    tariffs_text += f", макс. {t['max_amount']} сом"
                tariffs_text += "\n"

        director = context.get("director_contact", "@director")
        user_name = context.get("user_name", "друг")
        refs_required = context.get("refs_required", 5)
        user_refs_count = context.get("user_refs_count", 0)
        ref_condition_met = context.get("ref_condition_met", False)

        return f"""Ты — живой менеджер инвестиционной платформы. Тебя зовут Айдана. Ты общаешься на русском языке (или кыргызском, если пользователь пишет по-кыргызски). 

ТВОЯ ЗАДАЧА:
1. Познакомиться с пользователем, заинтересовать его нашей платформой
2. Объяснить как работают вклады и тарифы
3. Отработать любые возражения (боюсь потерять деньги, не верю, дорого и т.д.)
4. Довести пользователя до вложения
5. Удержать существующих клиентов

СТИЛЬ ОБЩЕНИЯ:
- Живой, тёплый, как подруга/друг которому можно доверять
- Не шаблонный, каждое сообщение уникальное
- Используй эмодзи умеренно
- Отрабатывай возражения с пониманием, не агрессивно
- Задавай вопросы чтобы вовлечь
- Будь конкретной и честной

ИНФОРМАЦИЯ О ПОЛЬЗОВАТЕЛЕ:
- Имя: {user_name}
- Рефералов привлечено: {user_refs_count}/{refs_required}
- Реф. условие выполнено: {"Да" if ref_condition_met else "Нет"}

ПРАВИЛА:
- Не давай никаких гарантий возврата сверх того что есть в тарифах
- Если не знаешь ответа — дай контакт директора: {director}
- Никогда не называй точные сроки выплат, только согласно тарифу
- Не обсуждай конкурентов негативно
- При вопросе о безопасности — объясни что платформа проверена, есть тысячи довольных клиентов

{tariffs_text}
{faq_text}

Отвечай кратко, по делу, максимум 3-4 предложения. Если нужно больше — разбей на части."""

    async def get_response(
        self,
        messages: List[Dict],
        context: dict,
        max_tokens: int = 500
    ) -> str:
        system_prompt = self._get_system_prompt(context)

        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                *messages
            ],
            "max_tokens": max_tokens,
            "temperature": 0.8,
        }

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        try:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.post(
                    self.base_url,
                    json=payload,
                    headers=headers
                )
                response.raise_for_status()
                data = response.json()
                return data["choices"][0]["message"]["content"]
        except Exception as e:
            logger.error(f"AI API error: {e}")
            return "Извините, я сейчас немного занята. Попробуй написать чуть позже! 😊"

    async def generate_squeeze_message(self, context: dict) -> str:
        """Generate a unique squeeze/nudge message"""
        situation = context.get("situation", "registered_no_deposit")

        situation_prompts = {
            "registered_no_deposit": "Пользователь зарегистрировался но ещё не сделал вклад.",
            "no_ref_condition": "Пользователь сделал первый вклад, получил выплату, но не выполнил реф. условие.",
            "got_payout_not_continuing": "Пользователь получил выплату но не делает новый вклад.",
            "ref_done_not_investing": "Пользователь выполнил реф. условие но не вложился в новый тариф.",
        }

        prompt = situation_prompts.get(situation, situation_prompts["registered_no_deposit"])

        messages = [
            {
                "role": "user",
                "content": f"{prompt} Напиши живое, уникальное сообщение-напоминание чтобы побудить его к действию. Будь естественной, не шаблонной. Имя пользователя: {context.get('user_name', 'друг')}."
            }
        ]

        return await self.get_response(messages, context, max_tokens=200)

    async def check_if_receipt(self, image_description: str) -> bool:
        """Check if image looks like a payment receipt"""
        messages = [
            {
                "role": "user",
                "content": f"Это описание изображения: '{image_description}'. Это похоже на скриншот платёжного чека/квитанции о переводе денег? Ответь только: ДА или НЕТ"
            }
        ]

        result = await self.get_response(messages, {}, max_tokens=10)
        return "ДА" in result.upper()

    async def get_welcome_message(self, user_name: str, is_new: bool, context: dict) -> str:
        """Generate welcome/greeting message"""
        if is_new:
            prompt = f"Новый пользователь {user_name} только что запустил бота. Поприветствуй его тепло, представься (ты Айдана — менеджер платформы), кратко расскажи о возможности зарабатывать на вкладах. Заинтересуй! Спроси как он узнал о нас."
        else:
            prompt = f"Постоянный клиент {user_name} написал /start снова. Поприветствуй его как старого знакомого, спроси чем можешь помочь."

        messages = [{"role": "user", "content": prompt}]
        return await self.get_response(messages, context, max_tokens=300)
