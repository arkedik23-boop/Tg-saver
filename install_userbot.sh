#!/usr/bin/env bash
# Переводит мост Claude для рабочего аккаунта на юзербот (вся история, расшифровка голосовых,
# ответы без лимита 24 ч). Запускать от root:  bash /opt/tg_saver/install_userbot.sh
# Антиделит-бот (tgsaver) НЕ трогает. Мост на минуту перезапускается.
set -e
APP=/opt/tg_saver
ST=/var/lib/tgclaude
U=tgclaude
TOUR=/opt/morgenshtern_bot/data
cd "$APP"

echo "== 1/6 Отдельный пользователь $U (без входа в систему)"
id "$U" &>/dev/null || useradd --system --home "$ST" --shell /usr/sbin/nologin "$U"
mkdir -p "$ST" && chown "$U:$U" "$ST" && chmod 700 "$ST"

echo "== 2/6 Ключи приложения Telegram (my.telegram.org)"
if [ ! -f "$ST/userbot.env" ]; then
  read -rp  "App api_id (цифры): " AID </dev/tty
  read -rsp "App api_hash (ввод скрыт): " AH </dev/tty; echo
  printf 'TG_API_ID=%s\nTG_API_HASH=%s\nWORK_ACCOUNT_ID=8659772934\nMCP_STATE_DIR=%s\n' "$AID" "$AH" "$ST" > "$ST/userbot.env"
  chown "$U:$U" "$ST/userbot.env"; chmod 600 "$ST/userbot.env"
fi

echo "== 3/6 Библиотеки (точные версии + контрольные суммы)"
rm -rf venv_mcp && python3 -m venv venv_mcp
venv_mcp/bin/pip install -q --require-hashes -r requirements-mcp.txt

echo "== 4/6 Перенос состояния моста в $ST и права"
for f in mcp_sent.db mcp_settings.json mcp_files; do
  [ -e "data/$f" ] && [ ! -e "$ST/$f" ] && mv "data/$f" "$ST/"
done
chown -R "$U:$U" "$ST"
# CRM бота тура: читать + менять статус. Даём через группу владельца, бот при этом работает как раньше.
if [ -f "$TOUR/crm.db" ]; then
  G=$(stat -c %G "$TOUR/crm.db")
  usermod -aG "$G" "$U"
  chgrp "$G" "$TOUR" && chmod g+rwx,g+s "$TOUR" && chmod g+rw "$TOUR/crm.db"
  # проход в папку бота без просмотра списка (.env бота остаётся 600) + база знаний и презентации
  chmod 710 /opt/morgenshtern_bot
  chmod 750 /opt/morgenshtern_bot/knowledge /opt/morgenshtern_bot/presentation 2>/dev/null || true
fi

echo "== 5/6 Сервис моста под $U с ограничениями"
cat > /etc/systemd/system/tgsaver-mcp.service <<UNIT
[Unit]
Description=TG Saver MCP (мост Claude: рабочий аккаунт через юзербот)
After=network-online.target

[Service]
User=$U
Group=$U
# рабочая папка — своя: библиотека MCP читает ".env" из текущей папки, а .env бота закрыт
WorkingDirectory=$ST
EnvironmentFile=$APP/.env
EnvironmentFile=$ST/userbot.env
Environment=DATA_DIR=$APP/data
ExecStart=$APP/venv_mcp/bin/python $APP/mcp_server.py
Restart=always
RestartSec=5
UMask=0007
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
ReadWritePaths=$ST $TOUR

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload

echo "== 6/6 Вход в рабочий аккаунт — номер, код из Телеги и облачный пароль вводишь ты"
if [ ! -f "$ST/work.session" ]; then
  sudo -u "$U" bash -c "set -a; . $ST/userbot.env; set +a; cd $APP && venv_mcp/bin/python userbot_login.py" </dev/tty
fi
echo "-- проверка доступа $U к нужным файлам:"
for f in "$APP/data/saver.db" "$TOUR/crm.db" /opt/morgenshtern_bot/knowledge/tour_info.md /opt/morgenshtern_bot/presentation/presentation.pdf; do
  [ -e "$f" ] || continue
  sudo -u "$U" test -r "$f" && echo "   ок: $f" || echo "   !! нет чтения: $f"
done
systemctl restart tgsaver-mcp
sleep 4
echo "мост: $(systemctl is-active tgsaver-mcp)   антиделит: $(systemctl is-active tgsaver)"
journalctl -u tgsaver-mcp -n 5 --no-pager -o cat | cut -c1-200
