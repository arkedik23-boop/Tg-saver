#!/usr/bin/env bash
# Проверяет GitHub и, если есть новые коммиты, обновляет бота и перезапускает.
cd /opt/tg_saver || exit 0
git fetch --quiet origin main || exit 0
LOCAL=$(git rev-parse HEAD)
REMOTE=$(git rev-parse origin/main)
if [ "$LOCAL" != "$REMOTE" ]; then
    git pull --quiet
    systemctl restart tgsaver
    systemctl is-enabled tgsaver-mcp &>/dev/null && systemctl restart tgsaver-mcp
    logger -t tgsaver-update "updated $LOCAL -> $REMOTE, restarted"
fi
# одноразовая установка моста для Claude (сама себя выключает после успеха)
[ -f /opt/tg_saver/mcp_autoinstall.sh ] && bash /opt/tg_saver/mcp_autoinstall.sh
exit 0
