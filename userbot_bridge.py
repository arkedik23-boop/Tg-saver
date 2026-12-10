"""
Юзербот рабочего аккаунта для моста Claude: читает переписки напрямую из Telegram
(вся история, группы), расшифровывает голосовые штатной Premium-расшифровкой
и отправляет сообщения/файлы (только по вызову инструмента, который требует одобрения Арка).

Безопасность:
- сессия лежит в каталоге состояния (/var/lib/tgclaude, доступ только у пользователя tgclaude);
- при старте проверяем, что вошли именно в разрешённый аккаунт (WORK_ACCOUNT_ID), иначе не работаем;
- статус «в сети» не включаем, сообщения прочитанными не отмечаем, обновления не слушаем;
- никаких удалений, настроек, вступлений в чаты — в коде этого просто нет.
"""
import asyncio
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

TZ = timezone(timedelta(hours=4))  # Ереван
MAX_TEXT = 1500
SERVICE_IDS = {777000, 42777}   # служебные чаты Telegram (коды входа) — мосту туда нельзя


class Userbot:
    def __init__(self, state_dir: Path):
        self.state_dir = state_dir
        self.session = state_dir / "work.session"
        self.api_id = int(os.getenv("TG_API_ID", "0") or 0)
        self.api_hash = os.getenv("TG_API_HASH", "")
        self.allowed_id = int(os.getenv("WORK_ACCOUNT_ID", "0") or 0)
        self.client = None
        self.me = None
        self._lock = asyncio.Lock()
        self.cache = sqlite3.connect(state_dir / "transcripts.db", check_same_thread=False)
        self.cache.execute(
            "CREATE TABLE IF NOT EXISTS tr(chat_id INTEGER, msg_id INTEGER, text TEXT, ts INTEGER, "
            "PRIMARY KEY(chat_id, msg_id))"
        )
        self.cache.commit()

    @property
    def configured(self) -> bool:
        return bool(self.api_id and self.api_hash and self.allowed_id and self.session.is_file())

    async def c(self):
        """Ленивое подключение в цикле событий сервера."""
        async with self._lock:
            if self.client and self.client.is_connected():
                return self.client
            from telethon import TelegramClient
            from telethon.tl.functions.account import UpdateStatusRequest
            client = TelegramClient(str(self.session.with_suffix("")), self.api_id, self.api_hash,
                                    receive_updates=False, device_model="Nameless Claude bridge")
            await client.connect()
            if not await client.is_user_authorized():
                await client.disconnect()
                raise RuntimeError("Юзербот не авторизован — нужен вход через userbot_login.py.")
            me = await client.get_me()
            if me.id != self.allowed_id:
                await client.disconnect()
                raise RuntimeError("Сессия не от рабочего аккаунта — работа запрещена.")
            try:
                await client(UpdateStatusRequest(offline=True))  # не светимся «в сети»
            except Exception:  # noqa: BLE001
                pass
            await client.get_dialogs(limit=200)  # кэш собеседников для chat_id
            self.client, self.me = client, me
            return client

    # ---------- вспомогательное ----------
    @staticmethod
    def _ts(d: datetime) -> str:
        return d.astimezone(TZ).strftime("%d.%m %H:%M")

    @staticmethod
    def _name(e) -> str:
        if e is None:
            return "?"
        title = getattr(e, "title", None)
        if title:
            return title
        n = " ".join(x for x in [getattr(e, "first_name", ""), getattr(e, "last_name", "")] if x)
        un = getattr(e, "username", None)
        return f"{n or '?'} (@{un})" if un else (n or "?")

    async def _transcribe(self, client, peer, m) -> str | None:
        row = self.cache.execute("SELECT text FROM tr WHERE chat_id=? AND msg_id=?",
                                 (m.chat_id, m.id)).fetchone()
        if row:
            return row[0]
        from telethon.tl.functions.messages import TranscribeAudioRequest
        try:
            for _ in range(8):
                r = await client(TranscribeAudioRequest(peer=peer, msg_id=m.id))
                if not getattr(r, "pending", False) and r.text:
                    self.cache.execute("INSERT OR REPLACE INTO tr VALUES(?,?,?,?)",
                                       (m.chat_id, m.id, r.text, int(time.time())))
                    self.cache.commit()
                    return r.text
                await asyncio.sleep(2)
        except Exception as e:  # noqa: BLE001
            return f"(не расшифровалось: {type(e).__name__})"
        return "(расшифровка ещё готовится — спроси позже)"

    async def _fmt(self, client, peer, m, transcribe: bool) -> str:
        who = "Я" if m.out else self._name(await m.get_sender())
        text = (m.message or "").strip()
        media = ""
        if m.voice or m.video_note:
            kind = "голосовое" if m.voice else "кружок"
            dur = ""
            doc = m.voice or m.video_note
            for a in getattr(doc, "attributes", []):
                if getattr(a, "duration", None):
                    dur = f" {int(a.duration) // 60}:{int(a.duration) % 60:02d}"
            tr = await self._transcribe(client, peer, m) if transcribe else None
            media = f"[{kind}{dur}]" + (f" «{tr}»" if tr else "")
        elif m.photo:
            media = "[фото]"
        elif m.video:
            media = "[видео]"
        elif m.sticker:
            media = "[стикер]"
        elif m.document:
            media = f"[файл {getattr(m.file, 'name', None) or ''}]".replace(" ]", "]")
        elif m.media:
            media = "[вложение]"
        if len(text) > MAX_TEXT:
            text = text[:MAX_TEXT] + "… [обрезано]"
        return f"[{self._ts(m.date)}] {who}: {media} {text}".replace("  ", " ").rstrip()

    async def _entity(self, client, chat_id: int):
        if chat_id in SERVICE_IDS:
            raise PermissionError("служебный чат Telegram закрыт для моста")
        try:
            return await client.get_input_entity(chat_id)
        except Exception:  # noqa: BLE001
            await client.get_dialogs(limit=None)
            return await client.get_input_entity(chat_id)

    # ---------- инструменты ----------
    async def list_chats(self, hours: int, limit: int, include_groups: bool) -> str:
        client = await self.c()
        since = datetime.now(timezone.utc) - timedelta(hours=max(1, hours))
        out = []
        async for d in client.iter_dialogs(limit=300):
            if not d.message or d.message.date < since:
                if d.pinned:
                    continue
                break
            if not d.is_user and not include_groups:
                continue
            if d.is_user and (getattr(d.entity, "bot", False) or d.entity.id == self.me.id
                              or d.entity.id in SERVICE_IDS):
                continue
            last = await self._fmt(client, d.input_entity, d.message, transcribe=False)
            out.append(f"- {self._name(d.entity)} | chat_id {d.id} | непрочитано {d.unread_count} | "
                       f"последнее: {last[:200]}")
            if len(out) >= min(limit, 100):
                break
        return "\n".join(out) if out else f"За последние {hours} ч. переписок нет."

    async def unanswered(self, hours: int, include_groups: bool) -> str:
        client = await self.c()
        since = datetime.now(timezone.utc) - timedelta(hours=max(1, hours))
        now = datetime.now(timezone.utc)
        out = []
        async for d in client.iter_dialogs(limit=500):
            if not d.message or d.message.date < since:
                if d.pinned:
                    continue
                break
            if not d.is_user and not include_groups:
                continue
            if d.is_user and (getattr(d.entity, "bot", False) or d.entity.id == self.me.id
                              or d.entity.id in SERVICE_IDS):
                continue
            if d.message.out:
                continue
            waiting = []
            async for m in client.iter_messages(d.input_entity, limit=6):
                if m.out:
                    break
                waiting.append(await self._fmt(client, d.input_entity, m, transcribe=True))
            mins = int((now - d.message.date).total_seconds() // 60)
            ago = f"{mins // 1440} дн. {mins % 1440 // 60} ч." if mins >= 1440 else (
                f"{mins // 60} ч. {mins % 60} мин." if mins >= 60 else f"{mins} мин.")
            out.append(f"### {self._name(d.entity)} (chat_id {d.id}), ждёт {ago}\n"
                       + "\n".join(reversed(waiting)))
        return "\n\n".join(out) if out else f"Все ответы даны (за последние {hours} ч.)."

    async def read_chat(self, chat_id: int, hours: int, limit: int, transcribe: bool) -> str:
        client = await self.c()
        try:
            peer = await self._entity(client, chat_id)
        except PermissionError:
            return "Этот чат закрыт для моста."
        since = datetime.now(timezone.utc) - timedelta(hours=max(1, hours))
        msgs = []
        async for m in client.iter_messages(peer, limit=min(limit, 400)):
            if m.date < since:
                break
            msgs.append(m)
        if not msgs:
            return "Сообщений за этот период нет."
        ent = await client.get_entity(peer)
        lines = [await self._fmt(client, peer, m, transcribe) for m in reversed(msgs)]
        return f"Переписка с {self._name(ent)}:\n" + "\n".join(lines)

    async def search(self, query: str, days: int, limit: int) -> str:
        client = await self.c()
        since = datetime.now(timezone.utc) - timedelta(days=max(1, days))
        out = []
        async for m in client.iter_messages(None, search=query, limit=min(limit, 200)):
            if m.date < since:
                break
            if m.chat_id in SERVICE_IDS:
                continue
            chat = await m.get_chat()
            out.append(f"{self._name(chat)} (chat_id {m.chat_id}): "
                       + await self._fmt(client, m.input_chat, m, transcribe=False))
        return "\n".join(out) if out else "Ничего не найдено."

    async def chat_exists(self, client, chat_id: int):
        """Пишем только тем, с кем уже есть переписка (никаких холодных рассылок)."""
        peer = await self._entity(client, chat_id)
        async for _ in client.iter_messages(peer, limit=1):
            return peer
        return None

    async def send_text(self, chat_id: int, text: str) -> tuple[str, str]:
        client = await self.c()
        try:
            peer = await self.chat_exists(client, chat_id)
        except Exception:  # noqa: BLE001
            peer = None
        if not peer:
            return "", "С этим собеседником нет переписки — писать туда не буду."
        m = await client.send_message(peer, text, link_preview=False)
        return self._name(await client.get_entity(peer)), f"message_id {m.id}"

    async def send_file(self, chat_id: int, data: bytes, fname: str, caption: str,
                        as_photo: bool) -> tuple[str, str]:
        client = await self.c()
        try:
            peer = await self.chat_exists(client, chat_id)
        except Exception:  # noqa: BLE001
            peer = None
        if not peer:
            return "", "С этим собеседником нет переписки — писать туда не буду."
        f = await client.upload_file(data, file_name=fname)
        m = await client.send_file(peer, f, caption=caption or None, force_document=not as_photo)
        return self._name(await client.get_entity(peer)), f"message_id {m.id}"
