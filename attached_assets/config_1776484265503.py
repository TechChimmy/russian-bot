import os
from dataclasses import dataclass, field
from typing import List


@dataclass
class Config:
    # Telegram Bot Token (получить у @BotFather)
    BOT_TOKEN: str = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")

    # OpenAI / Anthropic API key
    OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "YOUR_OPENAI_API_KEY_HERE")
    AI_MODEL: str = os.getenv("AI_MODEL", "gpt-4o")

    # Database
    DATABASE_URL: str = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///invest_bot.db")

    # Admin panel
    ADMIN_PANEL_HOST: str = os.getenv("ADMIN_PANEL_HOST", "0.0.0.0")
    ADMIN_PANEL_PORT: int = int(os.getenv("ADMIN_PANEL_PORT", "8080"))
    ADMIN_PANEL_SECRET: str = os.getenv("ADMIN_PANEL_SECRET", "CHANGE_THIS_SECRET_KEY")

    # Timezone
    TIMEZONE: str = "Asia/Bishkek"

    # Refs needed to unlock tariffs
    REFS_REQUIRED: int = 5

    # Squeeze messages per day
    SQUEEZE_TIMES: List[str] = field(default_factory=lambda: ["09:00", "19:00"])

    # Backup
    BACKUP_DIR: str = "backups"

    # Director contact (default, can be changed in admin panel)
    DIRECTOR_CONTACT: str = "@director"
