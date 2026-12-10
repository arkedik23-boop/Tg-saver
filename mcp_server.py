"""
MCP-сервер для TG Saver: даёт Claude (чату и Claude Duet) читать переписки,
которые @Antidelite_bot сохраняет в data/saver.db, и отвечать в них.

- Читает базу в режиме read-only; пишет в неё только копию своих отправленных ответов.
- Отвечать можно только в уже существующие чаты разрешённых аккаунтов (не холодные рассылки),
  каждая отправка дублируется админу в чат с ботом.
- Видны только аккаунты из MCP_OWNER_IDS (по умолчанию — только ADMIN_ID),
  чужие люди, подключившие бота, сюда не попадают.
- Доступ по секретной ссылке: https://<домен>/<MCP_SECRET>/mcp

Запуск: python mcp_server.py  (переменные берутся из .env через systemd)
"""
import os
import re
import sqlite3
import time

import httpx
from mcp.types import ToolAnnotations
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

TZ = timezone(timedelta(hours=4))  # Asia/Yerevan
DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
DB_PATH = DATA_DIR / "saver.db"          # база бота — только чтение
SENT_PATH = DATA_DIR / "mcp_sent.db"     # своя база: копии ответов, отправленных через Claude
SENT_DAYS = 30
ADMIN_ID = int(os.environ["ADMIN_ID"])
SECRET = os.environ["MCP_SECRET"]
PORT = int(os.getenv("MCP_PORT", "8765"))
OWNER_IDS = {
    int(x) for x in os.getenv("MCP_OWNER_IDS", str(ADMIN_ID)).replace(" ", "").split(",") if x
}
BOT_TOKEN = os.environ["BOT_TOKEN"]
TG_API = os.getenv("TG_API", "https://api.telegram.org")
MAX_TEXT = 1500  # обрезаем гигантские простыни, чтобы не жечь лимиты

MEDIA_RU = {
    "photo": "фото", "video": "видео", "voice": "голосовое", "video_note": "кружок",
    "document": "файл", "audio": "аудио", "sticker": "стикер", "animation": "гифка",
}

mcp = FastMCP(
    "Telegram (TG Saver)",
    instructions=(
        "Read-only access to Ark's private Telegram chats, saved by his business bot. "
        "Covers only private 1-on-1 chats of the connected accounts (no groups/channels). "
        "Times are Yerevan time (UTC+4). 'Я' marks messages sent by the account owner. "
        "Start with unanswered_chats or list_chats, then read_chat for details. "
        "send_reply sends a real Telegram message as Ark: always show the exact text "
        "and get Ark's explicit approval before calling it."
    ),
    host="127.0.0.1",
    port=PORT,
    streamable_http_path=f"/{SECRET}/mcp",
    stateless_http=True,
    json_response=True,
    # снаружи стоит Caddy с HTTPS, Host будет внешний домен
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


def sent_db() -> sqlite3.Connection:
    con = sqlite3.connect(SENT_PATH, timeout=10)
    con.execute(
        "CREATE TABLE IF NOT EXISTS messages(conn_id TEXT, chat_id INTEGER, msg_id INTEGER, "
        "sender_id INTEGER, sender_name TEXT, text TEXT, media_type TEXT, file_path TEXT, "
        "ts INTEGER, PRIMARY KEY(conn_id, chat_id, msg_id))"
    )
    return con


def db() -> sqlite3.Connection:
    """База бота открывается ТОЛЬКО на чтение; ответы Claude подмешиваются из своей базы."""
    sent_db().close()
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("ATTACH DATABASE ? AS sent", (f"file:{SENT_PATH}?mode=ro",))
    con.execute(
        "CREATE TEMP VIEW allm AS SELECT * FROM main.messages "
        "UNION ALL SELECT * FROM sent.messages"
    )
    # LIKE в SQLite не понимает регистр кириллицы — ищем через питоновский lower()
    con.create_function("plower", 1, lambda t: (t or "").lower(), deterministic=True)
    return con


def allowed_conns(con, account: str | None = None) -> dict[str, sqlite3.Row]:
    """conn_id -> connection row, только разрешённые владельцы."""
    q = "SELECT id, owner_id, owner_name FROM connections WHERE owner_id IN (%s)" % ",".join(
        "?" * len(OWNER_IDS)
    )
    rows = con.execute(q, tuple(OWNER_IDS)).fetchall()
    if account:
        a = account.lower().lstrip("@")
        rows = [r for r in rows if a in (r["owner_name"] or "").lower() or a == str(r["owner_id"])]
    return {r["id"]: r for r in rows}


def fmt_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m %H:%M")


def fmt_msg(r, owner_id: int) -> str:
    who = "Я" if r["sender_id"] == owner_id else (r["sender_name"] or "?")
    text = (r["text"] or "").strip()
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT] + "… [обрезано]"
    media = f"[{MEDIA_RU.get(r['media_type'], r['media_type'])}] " if r["media_type"] else ""
    return f"[{fmt_ts(r['ts'])}] {who}: {media}{text}".rstrip()


def peer_name(con, conn_id: str, chat_id: int, owner_id: int) -> str:
    r = con.execute(
        "SELECT sender_name FROM allm WHERE conn_id=? AND chat_id=? AND sender_id!=? "
        "ORDER BY ts DESC LIMIT 1",
        (conn_id, chat_id, owner_id),
    ).fetchone()
    return r[0] if r else f"чат {chat_id}"


def placeholders(n: int) -> str:
    return ",".join("?" * n)


@mcp.tool()
def list_accounts() -> str:
    """Список подключённых Telegram-аккаунтов Арка, чьи переписки доступны."""
    with db() as con:
        conns = allowed_conns(con)
        if not conns:
            return "Нет доступных аккаунтов."
        out = []
        for cid, r in conns.items():
            n, last = con.execute(
                "SELECT COUNT(*), MAX(ts) FROM allm WHERE conn_id=?", (cid,)
            ).fetchone()
            last_s = fmt_ts(last) if last else "—"
            out.append(f"- {r['owner_name']} (id {r['owner_id']}): {n} сообщ., последнее {last_s}")
        return "\n".join(out)


@mcp.tool()
def list_chats(hours: int = 24, account: str | None = None, limit: int = 30) -> str:
    """Чаты с активностью за последние `hours` часов: собеседник, chat_id, число сообщений,
    кто написал последним и превью последнего сообщения. `account` — фильтр по имени аккаунта."""
    since = int(time.time()) - max(1, hours) * 3600
    with db() as con:
        conns = allowed_conns(con, account)
        if not conns:
            return "Нет доступных аккаунтов."
        rows = con.execute(
            f"SELECT conn_id, chat_id, COUNT(*) c, MAX(ts) t FROM allm "
            f"WHERE conn_id IN ({placeholders(len(conns))}) AND ts>=? "
            f"GROUP BY conn_id, chat_id ORDER BY t DESC LIMIT ?",
            (*conns, since, min(limit, 100)),
        ).fetchall()
        if not rows:
            return f"За последние {hours} ч. сообщений нет."
        out = []
        for r in rows:
            c = conns[r["conn_id"]]
            last = con.execute(
                "SELECT * FROM allm WHERE conn_id=? AND chat_id=? ORDER BY ts DESC, msg_id DESC LIMIT 1",
                (r["conn_id"], r["chat_id"]),
            ).fetchone()
            peer = peer_name(con, r["conn_id"], r["chat_id"], c["owner_id"])
            out.append(
                f"- {peer} | chat_id {r['chat_id']} | аккаунт {c['owner_name']} | "
                f"{r['c']} сообщ. | последнее: {fmt_msg(last, c['owner_id'])[:200]}"
            )
        return "\n".join(out)


@mcp.tool()
def unanswered_chats(hours: int = 24, account: str | None = None) -> str:
    """Чаты, где последнее сообщение от собеседника, а Арк ещё не ответил
    (за последние `hours` часов). Главный инструмент для проверки, кому надо ответить."""
    since = int(time.time()) - max(1, hours) * 3600
    with db() as con:
        conns = allowed_conns(con, account)
        if not conns:
            return "Нет доступных аккаунтов."
        chats = con.execute(
            f"SELECT conn_id, chat_id, MAX(ts) t FROM allm "
            f"WHERE conn_id IN ({placeholders(len(conns))}) AND ts>=? "
            f"GROUP BY conn_id, chat_id ORDER BY t DESC",
            (*conns, since),
        ).fetchall()
        out = []
        for ch in chats:
            c = conns[ch["conn_id"]]
            tail = con.execute(
                "SELECT * FROM allm WHERE conn_id=? AND chat_id=? ORDER BY ts DESC, msg_id DESC LIMIT 5",
                (ch["conn_id"], ch["chat_id"]),
            ).fetchall()
            if not tail or tail[0]["sender_id"] == c["owner_id"]:
                continue
            waiting = []
            for m in tail:
                if m["sender_id"] == c["owner_id"]:
                    break
                waiting.append(fmt_msg(m, c["owner_id"]))
            peer = peer_name(con, ch["conn_id"], ch["chat_id"], c["owner_id"])
            mins = (int(time.time()) - tail[0]["ts"]) // 60
            ago = f"{mins // 60} ч. {mins % 60} мин." if mins >= 60 else f"{mins} мин."
            out.append(
                f"### {peer} (chat_id {ch['chat_id']}, аккаунт {c['owner_name']}), ждёт {ago}\n"
                + "\n".join(reversed(waiting))
            )
        return "\n\n".join(out) if out else f"Все ответы даны (за последние {hours} ч.)."


@mcp.tool()
def read_chat(chat_id: int, hours: int = 48, limit: int = 80, account: str | None = None) -> str:
    """Переписка с одним собеседником (chat_id из list_chats) за последние `hours` часов,
    по порядку, не больше `limit` последних сообщений."""
    since = int(time.time()) - max(1, hours) * 3600
    with db() as con:
        conns = allowed_conns(con, account)
        rows = con.execute(
            f"SELECT * FROM allm WHERE conn_id IN ({placeholders(len(conns))}) "
            f"AND chat_id=? AND ts>=? ORDER BY ts DESC, msg_id DESC LIMIT ?",
            (*conns, chat_id, since, min(limit, 300)),
        ).fetchall() if conns else []
        if not rows:
            return "Сообщений нет (или чат недоступен)."
        c = conns[rows[0]["conn_id"]]
        peer = peer_name(con, rows[0]["conn_id"], chat_id, c["owner_id"])
        lines = [fmt_msg(r, conns[r["conn_id"]]["owner_id"]) for r in reversed(rows)]
        return f"Переписка с {peer} (аккаунт {c['owner_name']}):\n" + "\n".join(lines)


@mcp.tool()
def search_messages(query: str, days: int = 30, limit: int = 40, account: str | None = None) -> str:
    """Поиск слова/фразы по всем доступным перепискам за последние `days` дней."""
    since = int(time.time()) - max(1, days) * 86400
    with db() as con:
        conns = allowed_conns(con, account)
        if not conns:
            return "Нет доступных аккаунтов."
        rows = con.execute(
            f"SELECT * FROM allm WHERE conn_id IN ({placeholders(len(conns))}) "
            f"AND ts>=? AND plower(text) LIKE ? ORDER BY ts DESC LIMIT ?",
            (*conns, since, f"%{query.lower()}%", min(limit, 200)),
        ).fetchall()
        if not rows:
            return "Ничего не найдено."
        out = []
        for r in rows:
            c = conns[r["conn_id"]]
            peer = peer_name(con, r["conn_id"], r["chat_id"], c["owner_id"])
            out.append(f"{peer} (chat_id {r['chat_id']}): {fmt_msg(r, c['owner_id'])}")
        return "\n".join(out)


@mcp.tool()
def deleted_and_edited(hours: int = 24, account: str | None = None) -> str:
    """Что собеседники удалили или отредактировали за последние `hours` часов."""
    since = int(time.time()) - max(1, hours) * 3600
    with db() as con:
        conns = allowed_conns(con, account)
        if not conns:
            return "Нет доступных аккаунтов."
        rows = con.execute(
            f"SELECT * FROM events WHERE conn_id IN ({placeholders(len(conns))}) AND ts>=? "
            f"ORDER BY ts DESC LIMIT 100",
            (*conns, since),
        ).fetchall()
        if not rows:
            return f"За последние {hours} ч. ничего не удаляли и не меняли."
        out = []
        for r in rows:
            header = re.sub(r"<[^>]+>", "", r["header"] or "").strip()
            text = re.sub(r"<[^>]+>", "", r["text"] or "").strip()[:MAX_TEXT]
            out.append(f"[{fmt_ts(r['ts'])}] {header}\n{text}".rstrip())
        return "\n\n".join(out)


def _tg_err(desc: str) -> str:
    d = desc.lower()
    if "not enough rights" in d or "business" in d and "right" in d:
        return ("Нет права отвечать: в Telegram → Настройки → Telegram для бизнеса → Чат-боты "
                "→ @Antidelite_bot включи «Отвечать на сообщения». " + desc)
    if "24 hours" in d or "too old" in d or "chat not found" in d:
        return ("Telegram не даёт боту писать в этот чат: бизнес-бот может отвечать только там, "
                "где собеседник писал за последние 24 часа. " + desc)
    return "Telegram отказал: " + desc


@mcp.tool(annotations=ToolAnnotations(
    title="Отправить ответ в Telegram от имени Арка",
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True,
))
async def send_reply(chat_id: int, text: str, account: str | None = None) -> str:
    """Отправляет РЕАЛЬНОЕ сообщение собеседнику в Telegram от имени Арка (через бизнес-бота).
    Только в существующий чат (chat_id из list_chats/unanswered_chats) разрешённого аккаунта.
    Перед вызовом обязательно покажи Арку точный текст и получи его явное согласие.
    Telegram пускает только в чаты, где собеседник писал за последние 24 часа."""
    text = (text or "").strip()
    if not text:
        return "Пустой текст — нечего отправлять."
    if len(text) > 4000:
        return "Слишком длинно (больше 4000 символов) — сократи."
    with db() as con:
        conns = allowed_conns(con, account)
        if not conns:
            return "Нет доступных аккаунтов."
        row = con.execute(
            f"SELECT conn_id FROM allm WHERE conn_id IN ({placeholders(len(conns))}) "
            f"AND chat_id=? ORDER BY ts DESC LIMIT 1",
            (*conns, chat_id),
        ).fetchone()
        if not row:
            return "Такого чата нет среди переписок рабочего аккаунта — писать туда нельзя."
        c = conns[row["conn_id"]]
        peer = peer_name(con, row["conn_id"], chat_id, c["owner_id"])
    payload = {"business_connection_id": c["id"], "chat_id": chat_id, "text": text}
    async with httpx.AsyncClient(timeout=20) as http:
        r = (await http.post(f"{TG_API}/bot{BOT_TOKEN}/sendMessage", json=payload)).json()
        if not r.get("ok"):
            return _tg_err(r.get("description", "неизвестная ошибка"))
        msg = r["result"]
        # копия в СВОЮ базу (не в базу бота), чтобы unanswered_chats видел, что ответ дан
        try:
            w = sent_db()
            w.execute(
                "INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?,?,?,?)",
                (c["id"], chat_id, msg["message_id"], c["owner_id"],
                 f"{c['owner_name']} (через Claude)", text, None, None, int(time.time())),
            )
            w.execute("DELETE FROM messages WHERE ts<?", (int(time.time()) - SENT_DAYS * 86400,))
            w.commit()
            w.close()
        except Exception:  # noqa: BLE001
            pass
        # уведомление админу — чтобы ничего не уходило незаметно
        try:
            await http.post(f"{TG_API}/bot{BOT_TOKEN}/sendMessage", json={
                "chat_id": ADMIN_ID,
                "text": f"🤖 Claude ответил от аккаунта {c['owner_name']} → {peer}:\n\n{text}",
            })
        except Exception:  # noqa: BLE001
            pass
    return f"Отправлено {peer} (message_id {msg['message_id']})."


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
