import os
from dataclasses import dataclass, field
from typing import List


@dataclass
class Config:
    BOT_TOKEN: str = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
    OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "YOUR_OPENAI_API_KEY_HERE")
    AI_MODEL: str = os.getenv("AI_MODEL", "gpt-4o")
    DATABASE_URL: str = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///invest_bot.db")
    ADMIN_PANEL_HOST: str = os.getenv("ADMIN_PANEL_HOST", "0.0.0.0")
    ADMIN_PANEL_PORT: int = int(os.getenv("ADMIN_PANEL_PORT", "8080"))
    ADMIN_PANEL_SECRET: str = os.getenv("ADMIN_PANEL_SECRET", "CHANGE_THIS_SECRET_KEY")
    TIMEZONE: str = "Asia/Bishkek"
    REFS_REQUIRED: int = 5
    SQUEEZE_TIMES: List[str] = field(default_factory=lambda: ["09:00", "19:00"])
    BACKUP_DIR: str = "backups"
    DIRECTOR_CONTACT: str = "@director"
