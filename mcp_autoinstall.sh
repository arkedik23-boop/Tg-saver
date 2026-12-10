#!/usr/bin/env bash
# Одноразовая автоустановка моста для Claude. Запускается из autoupdate.sh (таймер, root).
# Бота НЕ трогает: только отдельный сервис tgsaver-mcp + Caddy (HTTPS).
# Итог и ссылку присылает админу в Telegram. Повторов максимум 3, раз в 15 минут.
APP=/opt/tg_saver
cd "$APP" || exit 0
[ -f .mcp_installed ] && exit 0
exec 9>/tmp/tgsaver-mcp-install.lock; flock -n 9 || exit 0

TRIES=$(cat .mcp_tries 2>/dev/null || echo 0)
LAST=$(stat -c %Y .mcp_tries 2>/dev/null || echo 0)
[ "$TRIES" -ge 3 ] && exit 0
[ "$TRIES" -gt 0 ] && [ $(( $(date +%s) - LAST )) -lt 900 ] && exit 0
echo $((TRIES + 1)) > .mcp_tries

TOKEN=$(grep '^BOT_TOKEN=' .env | cut -d= -f2-)
ADMIN=$(grep '^ADMIN_ID=' .env | cut -d= -f2)
say() { curl -s -o /dev/null "https://api.telegram.org/bot$TOKEN/sendMessage" \
          --data-urlencode "chat_id=$ADMIN" --data-urlencode "text=$1"; }

LOG=/var/log/tgsaver-mcp-install.log
MCP_OWNER_IDS_PRESET=8659772934 bash install_mcp.sh </dev/null >"$LOG" 2>&1
RC=$?
URL=$(grep -o 'https://[^ ]*/mcp' "$LOG" | tail -1)
BOT=$(systemctl is-active tgsaver)
if [ $RC -eq 0 ] && grep -q "ГОТОВО" "$LOG"; then
  touch .mcp_installed
  WORK=$(python3 -c "import sqlite3;r=sqlite3.connect('file:data/saver.db?mode=ro',uri=True).execute('SELECT owner_name FROM connections WHERE owner_id=8659772934').fetchone();print(r[0] if r else '')" 2>/dev/null)
  [ -n "$WORK" ] && W="Рабочий аккаунт найден: $WORK" || W="⚠️ Рабочий аккаунт 8659772934 ещё НЕ подключён к боту — подключи его (Автоматизация чатов → @Antidelite_bot), иначе Claude видеть нечего."
  say "✅ Мост для Claude установлен. Основной бот: $BOT.
$W

Ссылка для коннектора (никому не показывай!):
$URL

Добавь её: https://claude.ai/customize/connectors → «Добавить свой коннектор»."
else
  say "❌ Установка моста для Claude не удалась (попытка $((TRIES + 1)) из 3). Основной бот: $BOT — его это не задело.
Покажи Claude это:
$(tail -n 15 "$LOG")"
fi
