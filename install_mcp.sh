#!/usr/bin/env bash
# Подключает переписки TG Saver к Claude (чат и Claude Duet) как коннектор: чтение + ответы.
# Запускать от root на сервере, один раз:
#   bash /opt/tg_saver/install_mcp.sh
# В конце скрипт напечатает ссылку — её вставляешь в Claude: Настройки → Коннекторы → Добавить свой.
set -e
APP="$(cd "$(dirname "$0")" && pwd)"
cd "$APP"
ENV="$APP/.env"
PORT=8765

echo "== 1/4 Отдельное окружение для моста (бот и его библиотеки НЕ трогаем)"
# окружение каждый раз с нуля: так проверяются суммы ВСЕХ файлов, а не только новых
rm -rf venv_mcp && python3 -m venv venv_mcp
# точные версии + контрольные суммы: подменённый файл pip откажется ставить
venv_mcp/bin/pip install -q --require-hashes -r requirements-mcp.txt
cp "$ENV" "$ENV.bak.$(date +%s)"   # резервная копия настроек бота

echo "== 2/4 Секретный ключ и доступ к аккаунтам"
grep -q '^MCP_SECRET=' "$ENV" || echo "MCP_SECRET=$(openssl rand -hex 24)" >> "$ENV"
grep -q '^MCP_PORT=' "$ENV" || echo "MCP_PORT=$PORT" >> "$ENV"
if [ -n "$MCP_OWNER_IDS_PRESET" ]; then
  sed -i '/^MCP_OWNER_IDS=/d' "$ENV"
  echo "MCP_OWNER_IDS=$MCP_OWNER_IDS_PRESET" >> "$ENV"
elif ! grep -q '^MCP_OWNER_IDS=' "$ENV"; then
  ADMIN=$(grep '^ADMIN_ID=' "$ENV" | cut -d= -f2)
  echo "Подключённые к боту аккаунты:"
  python3 - <<'PY'
import sqlite3
db = sqlite3.connect("file:data/saver.db?mode=ro", uri=True)
for oid, name in db.execute("SELECT owner_id, owner_name FROM connections"):
    print(f"   {oid}  {name}")
PY
  echo "Какой аккаунт отдать Claude (читать и отвечать)? Впиши id РАБОЧЕГО аккаунта."
  read -rp "id рабочего аккаунта: " IDS </dev/tty || true
  [ -n "$IDS" ] || { echo "!! id не введён — ничего не открываю"; exit 1; }
  echo "MCP_OWNER_IDS=$IDS" >> "$ENV"
fi
chmod 600 "$ENV"

echo "== 3/4 Сервис tgsaver-mcp"
if ss -ltn | grep -q ":$PORT " && ! systemctl is-active -q tgsaver-mcp; then
  echo "!! Порт $PORT занят другой программой — ничего не ставлю, напиши Claude."; exit 1
fi
cat > /etc/systemd/system/tgsaver-mcp.service <<EOF
[Unit]
Description=TG Saver MCP (read-only доступ Claude к перепискам)
After=network-online.target tgsaver.service

[Service]
WorkingDirectory=$APP
EnvironmentFile=$ENV
ExecStart=$APP/venv_mcp/bin/python mcp_server.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now tgsaver-mcp
systemctl restart tgsaver-mcp

echo "== 4/4 HTTPS (Caddy) — свой блок рядом с существующими, чужие НЕ трогаем"
IP=$(curl -s4 https://api.ipify.org || hostname -I | awk '{print $1}')
DOMAIN="${MCP_DOMAIN:-tg.${IP//./-}.sslip.io}"
CF=/etc/caddy/Caddyfile
if ss -ltnp | grep -E ':(80|443) ' | grep -vq caddy; then
  echo "!! Порт 80/443 занят не Caddy:"; ss -ltnp | grep -E ':(80|443) '
  echo "!! Caddy не трогаю, напиши Claude."; exit 1
fi
command -v caddy >/dev/null || { apt-get update -y; DEBIAN_FRONTEND=noninteractive apt-get install -y caddy; }
if ! grep -q '# tgsaver-mcp-begin' "$CF" 2>/dev/null; then
  BK="$CF.bak.$(date +%s)"; cp "$CF" "$BK" 2>/dev/null || : > "$BK"
  printf '\n# tgsaver-mcp-begin\n%s {\n\treverse_proxy 127.0.0.1:%s\n}\n# tgsaver-mcp-end\n' "$DOMAIN" "$PORT" >> "$CF"
  if ! caddy validate --config "$CF" --adapter caddyfile >/tmp/caddy-validate.log 2>&1; then
    cp "$BK" "$CF"; echo "!! Конфиг не прошёл проверку — вернул как было:"; tail -5 /tmp/caddy-validate.log; exit 1
  fi
  systemctl reload caddy   # плавная перезагрузка, без обрыва MayFlowers
fi

SECRET=$(grep '^MCP_SECRET=' "$ENV" | cut -d= -f2)
URL="https://$DOMAIN/$SECRET/mcp"
echo "Жду сертификат HTTPS..."
for i in $(seq 1 30); do
  code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "$URL" \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"check","version":"1"}}}' || true)
  [ "$code" = "200" ] && break; sleep 3
done
echo
echo "Основной бот tgsaver: $(systemctl is-active tgsaver)"
if [ "$code" = "200" ]; then echo "ГОТОВО. Работает."; else echo "!! Ответ $code — сертификат ещё не выдан или что-то не так. Пришли Claude вывод: journalctl -u caddy -n 30"; fi
echo "Ссылка для Claude (никому не показывай, по ней читаются переписки):"
echo
echo "   $URL"
echo
