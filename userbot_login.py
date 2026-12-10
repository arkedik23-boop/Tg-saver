"""
Одноразовый вход юзербота в рабочий аккаунт. Запускать на сервере под пользователем tgclaude
(это делает install_userbot.sh). Номер, код из Telegram и облачный пароль вводишь ТЫ.
"""
import asyncio
import getpass
import os
import sys
from pathlib import Path

from telethon import TelegramClient

STATE = Path(os.environ["MCP_STATE_DIR"])
ALLOWED = int(os.environ["WORK_ACCOUNT_ID"])


async def main():
    session = STATE / "work"
    client = TelegramClient(str(session), int(os.environ["TG_API_ID"]), os.environ["TG_API_HASH"],
                            receive_updates=False, device_model="Nameless Claude bridge")
    await client.start(
        phone=lambda: input("Номер рабочего аккаунта (+374… / +7…): ").strip(),
        code_callback=lambda: input("Код из Telegram: ").strip(),
        password=lambda: getpass.getpass("Облачный пароль (ввод скрыт): "),
    )
    me = await client.get_me()
    if me.id != ALLOWED:
        print(f"!! Это не рабочий аккаунт (id {me.id}). Выхожу и удаляю сессию.")
        await client.log_out()
        sys.exit(1)
    await client.disconnect()
    os.chmod(STATE / "work.session", 0o600)
    print(f"Вход выполнен: {me.first_name} (@{me.username}). Сессия сохранена, доступ только у tgclaude.")


asyncio.run(main())
