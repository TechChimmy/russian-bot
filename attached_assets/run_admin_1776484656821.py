#!/usr/bin/env python3
"""Запуск веб-панели администратора"""
import os
import sys

# Load .env
from dotenv import load_dotenv
load_dotenv()

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from admin_panel.app import app

if __name__ == "__main__":
    port = int(os.getenv("ADMIN_PANEL_PORT", "8080"))
    print(f"🌐 Панель администратора запущена: http://localhost:{port}")
    print(f"🔑 Войдите используя ваш Telegram ID и пароль из .env файла")
    app.run(
        host="0.0.0.0",
        port=port,
        debug=False
    )
