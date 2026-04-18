#!/usr/bin/env python3
"""
Скрипт для добавления первого администратора в базу данных.
Запустите ПОСЛЕ первого запуска бота.
"""
import sqlite3
import sys
import os

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "invest_bot.db")

def add_admin():
    print("=" * 50)
    print("Добавление администратора в базу данных")
    print("=" * 50)

    telegram_id = input("\nВведите ваш Telegram ID (узнать у @userinfobot): ").strip()
    name = input("Введите ваше имя: ").strip()

    try:
        telegram_id = int(telegram_id)
    except ValueError:
        print("Telegram ID должен быть числом!")
        sys.exit(1)

    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()

        cursor.execute("""
            INSERT OR REPLACE INTO admins (telegram_id, name, role, added_at)
            VALUES (?, ?, 'admin', datetime('now'))
        """, (telegram_id, name))

        conn.commit()
        conn.close()

        print(f"\nАдминистратор добавлен!")
        print(f"   Имя: {name}")
        print(f"   Telegram ID: {telegram_id}")
        print(f"   Роль: Администратор")
        print(f"\nТеперь войдите в панель: http://localhost:8080")
        print(f"   Telegram ID: {telegram_id}")
        print(f"   Пароль: из переменной среды ADMIN_PASSWORD")

    except Exception as e:
        print(f"Ошибка: {e}")
        print("Убедитесь что бот был запущен хотя бы один раз (для создания базы данных)")
        sys.exit(1)

if __name__ == "__main__":
    add_admin()
