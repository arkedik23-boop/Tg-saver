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
import ipaddress
import json
import os
import socket
from urllib.parse import urlparse, parse_qs
import re
import sqlite3
import time

import httpx
from mcp.types import ToolAnnotations
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from userbot_bridge import Userbot

TZ = timezone(timedelta(hours=4))  # Asia/Yerevan
DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
DB_PATH = DATA_DIR / "saver.db"          # база бота — только чтение
STATE_DIR = Path(os.getenv("MCP_STATE_DIR", str(DATA_DIR)))   # своё состояние моста (/var/lib/tgclaude)
STATE_DIR.mkdir(parents=True, exist_ok=True)
SENT_PATH = STATE_DIR / "mcp_sent.db"     # своя база: копии ответов, отправленных через Claude
SENT_DAYS = 30
SETTINGS = STATE_DIR / "mcp_settings.json"   # настройки моста (копии в бот вкл/выкл)
LIB_DIR = STATE_DIR / "mcp_files"        # библиотека файлов для отправки (презентации, прайсы)
MAX_FILE = 49 * 1024 * 1024             # лимит Bot API на загрузку — 50 МБ
PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp"}
TOUR_DIR = Path(os.getenv("TOUR_DIR", "/opt/morgenshtern_bot"))   # бот тура @Morgenstern_am_bot
TOUR_DB = TOUR_DIR / "data" / "crm.db"
TOUR_FILES = TOUR_DIR / "presentation"
TOUR_PREFIX = "тур/"
TOUR_STATUS = {"new": "🆕 Новый", "talking": "💬 В диалоге", "waiting": "⏳ Ждёт оплаты",
               "paid": "✅ Оплатил", "lost": "❌ Отказ"}
ADMIN_ID = int(os.environ["ADMIN_ID"])
SECRET = os.environ["MCP_SECRET"]
PORT = int(os.getenv("MCP_PORT", "8765"))
OWNER_IDS = {
    int(x) for x in os.getenv("MCP_OWNER_IDS", str(ADMIN_ID)).replace(" ", "").split(",") if x
}
BOT_TOKEN = os.environ["BOT_TOKEN"]
TG_API = os.getenv("TG_API", "https://api.telegram.org")
UB = Userbot(STATE_DIR)   # юзербот рабочего аккаунта (если настроен — читает и пишет напрямую)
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
        "and get Ark's explicit approval before calling it. "
        "send_file sends a real file (from list_library or a link) as Ark — same rule: "
        "show file, recipient and caption, get explicit approval first."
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
    if UB.configured:
        return ("Рабочий аккаунт подключён напрямую (юзербот): вся история, группы, расшифровка "
                f"голосовых, ответы без ограничения 24 часа. id {UB.allowed_id}.")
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
async def list_chats(hours: int = 24, account: str | None = None, limit: int = 30,
                     include_groups: bool = False) -> str:
    """Чаты с активностью за последние `hours` часов: собеседник, chat_id, кто написал последним
    и превью последнего сообщения. `include_groups` — показывать и группы/каналы."""
    if UB.configured:
        return await UB.list_chats(hours, limit, include_groups)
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
async def unanswered_chats(hours: int = 24, account: str | None = None,
                           include_groups: bool = False) -> str:
    """Чаты, где последнее сообщение от собеседника, а Арк ещё не ответил
    (за последние `hours` часов; для поиска забытых клиентов бери 168–720).
    Голосовые показываются расшифрованными. Главный инструмент для проверки, кому надо ответить."""
    if UB.configured:
        return await UB.unanswered(hours, include_groups)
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
async def read_chat(chat_id: int, hours: int = 48, limit: int = 80, account: str | None = None,
                    transcribe_voice: bool = True) -> str:
    """Переписка с одним собеседником (chat_id из list_chats) за последние `hours` часов,
    по порядку, не больше `limit` последних сообщений. Голосовые и кружки расшифровываются
    (Premium-расшифровка Telegram), если подключён юзербот."""
    if UB.configured:
        return await UB.read_chat(chat_id, hours, limit, transcribe_voice)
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
async def search_messages(query: str, days: int = 30, limit: int = 40, account: str | None = None) -> str:
    """Поиск слова/фразы по всем доступным перепискам за последние `days` дней."""
    if UB.configured:
        return await UB.search(query, days, limit)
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


def _settings() -> dict:
    try:
        return json.loads(SETTINGS.read_text())
    except Exception:  # noqa: BLE001
        return {}


def _copies_on() -> bool:
    return bool(_settings().get("copies_to_bot", False))   # по умолчанию ВЫКЛ


@mcp.tool()
def copies_to_bot(enabled: bool) -> str:
    """Включает/выключает копии «🤖 Claude ответил / отправил файл» в чат с @Antidelite_bot.
    По умолчанию выключено — Арк сам видит отправленное в рабочем аккаунте."""
    st = _settings()
    st["copies_to_bot"] = bool(enabled)
    SETTINGS.write_text(json.dumps(st))
    return "Копии в бот включены." if enabled else "Копии в бот выключены."


async def _copy_to_admin(text: str) -> None:
    if not _copies_on():
        return
    try:
        async with httpx.AsyncClient(timeout=20) as http:
            await http.post(f"{TG_API}/bot{BOT_TOKEN}/sendMessage",
                            json={"chat_id": ADMIN_ID, "text": text})
    except Exception:  # noqa: BLE001
        pass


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
    """Отправляет РЕАЛЬНОЕ сообщение собеседнику в Telegram от имени Арка.
    Только в существующий чат (chat_id из list_chats/unanswered_chats) рабочего аккаунта.
    Перед вызовом обязательно покажи Арку точный текст и получи его явное согласие.
    Через юзербот ограничения 24 часа нет; через бизнес-бота — только в течение суток."""
    text = (text or "").strip()
    if not text:
        return "Пустой текст — нечего отправлять."
    if len(text) > 4000:
        return "Слишком длинно (больше 4000 символов) — сократи."
    if UB.configured:
        peer, res = await UB.send_text(chat_id, text)
        if not peer:
            return res
        await _copy_to_admin(f"🤖 Claude ответил → {peer}:\n\n{text}")
        return f"Отправлено {peer} ({res})."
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
        # копия админу — только если включено (copies_to_bot)
        if _copies_on():
            try:
                await http.post(f"{TG_API}/bot{BOT_TOKEN}/sendMessage", json={
                    "chat_id": ADMIN_ID,
                    "text": f"🤖 Claude ответил от аккаунта {c['owner_name']} → {peer}:\n\n{text}",
                })
            except Exception:  # noqa: BLE001
                pass
    return f"Отправлено {peer} (message_id {msg['message_id']})."



# ---------- файлы ----------
def _safe_name(name: str) -> str:
    name = re.sub(r"[^\w.\- ()]+", "_", (name or "").strip(), flags=re.U).strip(" .")
    return name[:120] or "file"


def _direct_url(url: str) -> str:
    """Ссылки «поделиться» Google Диска / Dropbox → прямое скачивание."""
    u = urlparse(url)
    if "drive.google.com" in u.netloc:
        m = re.search(r"/d/([\w-]+)", u.path)
        fid = m.group(1) if m else (parse_qs(u.query).get("id") or [None])[0]
        if fid:
            return f"https://drive.google.com/uc?export=download&id={fid}&confirm=t"
    if "docs.google.com" in u.netloc and "/presentation/d/" in u.path:
        fid = re.search(r"/d/([\w-]+)", u.path).group(1)
        return f"https://docs.google.com/presentation/d/{fid}/export/pdf"
    if "dropbox.com" in u.netloc:
        return re.sub(r"([?&])dl=0", r"\1dl=1", url) if "dl=0" in url else url + ("&" if "?" in url else "?") + "dl=1"
    return url


def _check_public(url: str) -> str | None:
    """Только https и только публичные адреса — сервер не должен лезть во внутреннюю сеть."""
    u = urlparse(url)
    if u.scheme != "https" or not u.hostname:
        return "Нужна ссылка https://"
    try:
        for info in socket.getaddrinfo(u.hostname, 443):
            ip = ipaddress.ip_address(info[4][0])
            if not ip.is_global:
                return "Эта ссылка ведёт во внутреннюю сеть — не качаю."
    except Exception:  # noqa: BLE001
        return "Не получается найти этот адрес."
    return None


async def _download(url: str) -> tuple[bytes | None, str, str]:
    """-> (данные, имя файла из ответа, ошибка)"""
    url = _direct_url(url)
    err = _check_public(url)
    if err:
        return None, "", err
    async with httpx.AsyncClient(timeout=60, follow_redirects=True, max_redirects=5) as http:
        async with http.stream("GET", url) as r:
            if _check_public(str(r.url)):
                return None, "", "Ссылка перенаправила во внутреннюю сеть — не качаю."
            if r.status_code != 200:
                return None, "", f"Файл не скачался (код {r.status_code}). Проверь, что доступ по ссылке открыт."
            ctype = r.headers.get("content-type", "")
            if "text/html" in ctype:
                return None, "", ("По ссылке открывается страница, а не файл. Для Google Диска включи "
                                  "доступ «Все, у кого есть ссылка».")
            buf = bytearray()
            async for chunk in r.aiter_bytes():
                buf += chunk
                if len(buf) > MAX_FILE:
                    return None, "", "Файл больше 50 МБ — Telegram столько не пропустит."
            cd = r.headers.get("content-disposition", "")
            m = re.search(r"filename\*=UTF-8''([^;]+)|filename=\"?([^\";]+)", cd)
            from urllib.parse import unquote
            fname = unquote((m.group(1) or m.group(2))) if m else Path(urlparse(str(r.url)).path).name
            return bytes(buf), fname, ""


def _resolve_chat(chat_id: int, account: str | None):
    """-> (connection row, имя собеседника) или (None, ошибка). Только существующие чаты рабочего аккаунта."""
    with db() as con:
        conns = allowed_conns(con, account)
        if not conns:
            return None, "Нет доступных аккаунтов."
        row = con.execute(
            f"SELECT conn_id FROM allm WHERE conn_id IN ({placeholders(len(conns))}) "
            f"AND chat_id=? ORDER BY ts DESC LIMIT 1",
            (*conns, chat_id),
        ).fetchone()
        if not row:
            return None, "Такого чата нет среди переписок рабочего аккаунта — писать туда нельзя."
        c = conns[row["conn_id"]]
        return c, peer_name(con, row["conn_id"], chat_id, c["owner_id"])


@mcp.tool()
def list_library() -> str:
    """Файлы в библиотеке (презентации, прайсы и т.п.), которые можно отправить через send_file."""
    LIB_DIR.mkdir(parents=True, exist_ok=True)
    out = [f"- {p.name} ({p.stat().st_size / 1024 / 1024:.1f} МБ)"
           for p in sorted(LIB_DIR.iterdir()) if p.is_file()]
    if TOUR_FILES.is_dir():
        out += [f"- {TOUR_PREFIX}{p.name} ({p.stat().st_size / 1024 / 1024:.1f} МБ) — из бота тура"
                for p in sorted(TOUR_FILES.iterdir())
                if p.is_file() and p.suffix.lower() in {".pdf", ".jpg", ".jpeg", ".png", ".webp"}]
    return "\n".join(out) if out else "Библиотека пуста. Добавь файл через save_to_library."


@mcp.tool(annotations=ToolAnnotations(
    title="Сохранить файл по ссылке в библиотеку",
    readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True,
))
async def save_to_library(url: str, name: str) -> str:
    """Скачивает файл по ссылке (Google Диск, Google Slides, Dropbox или прямая https-ссылка)
    и сохраняет в библиотеку под именем `name` (расширение подставится само).
    Никому ничего не отправляет."""
    data, fname, err = await _download(url)
    if err:
        return err
    ext = Path(name).suffix or Path(fname).suffix or ".pdf"
    target = LIB_DIR / _safe_name(Path(name).stem + ext.lower())
    LIB_DIR.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return f"Сохранено в библиотеку: {target.name} ({len(data) / 1024 / 1024:.1f} МБ)."


@mcp.tool(annotations=ToolAnnotations(
    title="Отправить файл в Telegram от имени Арка",
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True,
))
async def send_file(chat_id: int, library_file: str | None = None, file_url: str | None = None,
                    caption: str | None = None, account: str | None = None) -> str:
    """Отправляет РЕАЛЬНЫЙ файл собеседнику в Telegram от имени Арка (через бизнес-бота):
    либо из библиотеки (`library_file` — имя из list_library), либо разово по ссылке (`file_url`).
    Картинки уходят как фото, остальное — документом. `caption` — подпись (необязательно).
    Перед вызовом обязательно покажи Арку, какой файл, кому и с какой подписью, и получи явное согласие.
    Telegram пускает только в чаты, где собеседник писал за последние 24 часа."""
    if bool(library_file) == bool(file_url):
        return "Укажи что-то одно: library_file (из библиотеки) или file_url (ссылка)."
    if UB.configured:
        c, peer = None, ""
    else:
        c, peer = _resolve_chat(chat_id, account)
        if c is None:
            return peer
    if library_file:
        if library_file.startswith(TOUR_PREFIX):
            path = TOUR_FILES / Path(library_file[len(TOUR_PREFIX):]).name   # только сама папка, без ../
        else:
            path = LIB_DIR / _safe_name(library_file)
        if not path.is_file():
            return "Такого файла нет в библиотеке. Посмотри list_library."
        data, fname = path.read_bytes(), path.name
    else:
        data, fname, err = await _download(file_url)
        if err:
            return err
        fname = _safe_name(fname or "file.pdf")
    caption = (caption or "").strip()[:1000]
    is_photo = Path(fname).suffix.lower() in PHOTO_EXT and len(data) <= 10 * 1024 * 1024
    if UB.configured:
        peer, res = await UB.send_file(chat_id, data, fname, caption, is_photo)
        if not peer:
            return res
        await _copy_to_admin(f"🤖 Claude отправил файл → {peer}:\n📎 {fname}"
                             + (f"\n\n{caption}" if caption else ""))
        return f"Файл {fname} отправлен {peer} ({res})."
    method, field = ("sendPhoto", "photo") if is_photo else ("sendDocument", "document")
    form = {"business_connection_id": c["id"], "chat_id": str(chat_id)}
    if caption:
        form["caption"] = caption
    async with httpx.AsyncClient(timeout=120) as http:
        r = (await http.post(f"{TG_API}/bot{BOT_TOKEN}/{method}", data=form,
                             files={field: (fname, data)})).json()
        if not r.get("ok"):
            return _tg_err(r.get("description", "неизвестная ошибка"))
        msg = r["result"]
        try:
            w = sent_db()
            w.execute(
                "INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?,?,?,?)",
                (c["id"], chat_id, msg["message_id"], c["owner_id"],
                 f"{c['owner_name']} (через Claude)", f"[файл {fname}] {caption}".strip(),
                 "photo" if is_photo else "document", None, int(time.time())),
            )
            w.commit()
            w.close()
        except Exception:  # noqa: BLE001
            pass
        if _copies_on():
            try:
                await http.post(f"{TG_API}/bot{BOT_TOKEN}/sendMessage", json={
                    "chat_id": ADMIN_ID,
                    "text": f"🤖 Claude отправил файл от аккаунта {c['owner_name']} → {peer}:\n"
                            f"📎 {fname}" + (f"\n\n{caption}" if caption else ""),
                })
            except Exception:  # noqa: BLE001
                pass
    return f"Файл {fname} отправлен {peer} (message_id {msg['message_id']})."



# ---------- бот тура Моргенштерна: CRM и база знаний (только чтение) ----------
def tour_db() -> sqlite3.Connection | None:
    if not TOUR_DB.is_file():
        return None
    con = sqlite3.connect(f"file:{TOUR_DB}?mode=ro", uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    con.create_function("plower", 1, lambda t: (t or "").lower(), deterministic=True)
    return con


def _utc_to_local(s: str | None) -> str:
    if not s:
        return "—"
    try:
        return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc).astimezone(TZ).strftime("%d.%m %H:%M")
    except ValueError:
        return s


def _client_line(r) -> str:
    who = r["name"] or r["full_name"] or "?"
    un = f" @{r['username']}" if r["username"] else ""
    bits = [TOUR_STATUS.get(r["status"], r["status"]), f"{who}{un}", f"tg_id {r['tg_id']}"]
    if r["phone"]:
        bits.append(f"тел. {r['phone']}")
    if r["people_count"]:
        bits.append(f"{r['people_count']} чел.")
    if r["manager_requested"]:
        bits.append("просил менеджера")
    if r["presentation_sent"]:
        bits.append("презентацию получил")
    bits.append(f"обновлён {_utc_to_local(r['updated_at'])}")
    line = " | ".join(bits)
    if r["comment"]:
        line += f"\n    комментарий: {r['comment'][:300]}"
    return line


@mcp.tool()
def tour_stats() -> str:
    """Сводка по CRM бота тура Моргенштерна (@Morgenstern_am_bot): сколько клиентов в каждом статусе
    и сколько необработанных заявок с сайта."""
    con = tour_db()
    if not con:
        return "База бота тура не найдена на сервере."
    with con:
        rows = con.execute("SELECT status, COUNT(*) c FROM users GROUP BY status").fetchall()
        sl = con.execute("SELECT COUNT(*), SUM(handled=0) FROM site_leads").fetchone()
    out = [f"{TOUR_STATUS.get(r['status'], r['status'])}: {r['c']}" for r in rows]
    out.append(f"Заявки с сайта: {sl[0]} всего, необработанных {sl[1] or 0}")
    return "\n".join(out)


@mcp.tool()
def tour_clients(status: str | None = None, days: int = 30, limit: int = 50) -> str:
    """Клиенты из CRM бота тура, свежие сверху. `status`: new | talking | waiting (ждёт оплаты) |
    paid (оплатил) | lost (отказ); пусто — все. `days` — обновлённые за последние N дней."""
    con = tour_db()
    if not con:
        return "База бота тура не найдена на сервере."
    q = "SELECT * FROM users WHERE updated_at >= datetime('now', ?)"
    args: list = [f"-{max(1, days)} days"]
    if status:
        q += " AND status=?"
        args.append(status)
    q += " ORDER BY updated_at DESC LIMIT ?"
    args.append(min(limit, 200))
    with con:
        rows = con.execute(q, args).fetchall()
    if not rows:
        return "Никого не найдено."
    return "\n".join(f"- {_client_line(r)}" for r in rows)


@mcp.tool()
def tour_site_leads(only_new: bool = True, limit: int = 50) -> str:
    """Заявки с сайта тура (имя, телефон, Telegram, сколько человек, комментарий).
    `only_new` — только необработанные."""
    con = tour_db()
    if not con:
        return "База бота тура не найдена на сервере."
    q = "SELECT * FROM site_leads" + (" WHERE handled=0" if only_new else "") + \
        " ORDER BY id DESC LIMIT ?"
    with con:
        rows = con.execute(q, (min(limit, 200),)).fetchall()
    if not rows:
        return "Заявок нет."
    out = []
    for r in rows:
        out.append(
            f"- #{r['id']} {_utc_to_local(r['created_at'])} | {r['name'] or '?'} | тел. {r['phone'] or '—'} | "
            f"tg {r['telegram'] or '—'} | {r['people_count'] or '?'} чел. | "
            f"{'обработана' if r['handled'] else 'НОВАЯ'}"
            + (f"\n    {r['comment'][:300]}" if r["comment"] else "")
        )
    return "\n".join(out)


@mcp.tool()
def tour_client(query: str, messages: int = 40) -> str:
    """Карточка клиента бота тура: ищет по tg_id, @username, имени или телефону.
    Показывает статус, контакты, заметки менеджера и последние `messages` сообщений его диалога с ботом."""
    con = tour_db()
    if not con:
        return "База бота тура не найдена на сервере."
    qq = query.strip().lstrip("@")
    with con:
        if qq.isdigit():
            rows = con.execute("SELECT * FROM users WHERE tg_id=?", (int(qq),)).fetchall()
        else:
            like = f"%{qq.lower()}%"
            rows = con.execute(
                "SELECT * FROM users WHERE plower(username) LIKE ? OR plower(name) LIKE ? "
                "OR plower(full_name) LIKE ? OR phone LIKE ? ORDER BY updated_at DESC LIMIT 5",
                (like, like, like, f"%{qq}%"),
            ).fetchall()
        if not rows:
            return "Клиент не найден."
        out = []
        for r in rows[:3]:
            out.append("### " + _client_line(r))
            for n in con.execute("SELECT text, created_at FROM notes WHERE tg_id=? ORDER BY id",
                                 (r["tg_id"],)).fetchall():
                out.append(f"  📝 [{_utc_to_local(n['created_at'])}] {n['text'][:500]}")
            msgs = con.execute(
                "SELECT role, content, created_at FROM messages WHERE tg_id=? ORDER BY id DESC LIMIT ?",
                (r["tg_id"], min(messages, 200)),
            ).fetchall()
            role = {"user": "Клиент", "assistant": "Бот", "manager": "Менеджер"}
            for m in reversed(msgs):
                out.append(f"  [{_utc_to_local(m['created_at'])}] {role.get(m['role'], m['role'])}: "
                           f"{(m['content'] or '')[:MAX_TEXT]}")
        if len(rows) > 3:
            out.append(f"...и ещё {len(rows) - 3} похожих, уточни запрос.")
        return "\n".join(out)


@mcp.tool()
def tour_knowledge(part: str = "tour") -> str:
    """База знаний бота тура: цены, тарифы, программа, отель, билеты, условия оплаты.
    `part`: tour — общая база, vip — программа VIP. Сверяйся с ней, прежде чем отвечать клиентам."""
    f = TOUR_DIR / ("knowledge_base_vip.md" if part == "vip" else "knowledge/tour_info.md")
    if not f.is_file():
        return "Файл базы знаний не найден на сервере."
    return f.read_text(encoding="utf-8", errors="replace")[:60000]



@mcp.tool(annotations=ToolAnnotations(
    title="Изменить статус клиента в CRM бота тура",
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False,
))
def tour_set_status(tg_id: int, status: str, note: str | None = None) -> str:
    """Меняет статус клиента в CRM бота тура (например, на paid — «Оплатил») и, если нужно,
    добавляет заметку менеджера. `status`: new | talking | waiting | paid | lost.
    Перед вызовом обязательно предложи Арку изменение (кто, со статуса на статус, почему)
    и получи его явное согласие."""
    if status not in TOUR_STATUS:
        return "Неизвестный статус. Можно: " + ", ".join(f"{k} ({v})" for k, v in TOUR_STATUS.items())
    if not TOUR_DB.is_file():
        return "База бота тура не найдена на сервере."
    con = sqlite3.connect(TOUR_DB, timeout=10)
    try:
        # в режиме WAL запись от другого пользователя может испортить боту доступ — тогда не пишем
        if con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
            return "База бота в режиме WAL — запись отключена ради безопасности бота. Напиши Claude."
        row = con.execute("SELECT status, name, full_name, username FROM users WHERE tg_id=?",
                          (tg_id,)).fetchone()
        if not row:
            return "Клиент с таким tg_id не найден в CRM."
        old = row[0]
        con.execute("UPDATE users SET status=?, updated_at=CURRENT_TIMESTAMP WHERE tg_id=?",
                    (status, tg_id))
        if note and note.strip():
            con.execute("INSERT INTO notes(tg_id, text) VALUES(?, ?)",
                        (tg_id, "[Claude] " + note.strip()[:1000]))
        con.commit()
    finally:
        con.close()
    who = row[1] or row[2] or (f"@{row[3]}" if row[3] else str(tg_id))
    return (f"{who}: {TOUR_STATUS.get(old, old)} → {TOUR_STATUS[status]}"
            + (" (+ заметка)" if note else "") + ".")


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
