#!/usr/bin/env bash
# 開機/登入時自動跑：檢查今天有沒有跑過，沒有就補跑。
# 由 com.tzg.dashboard.boot.plist (RunAtLoad=true) 觸發。
set -u
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

LATEST="output/dashboard_latest.html"

# 排程改成每月 1 號更新一次：上次更新若不是這個月（1 號那次錯過了），才補跑
if [ -f "$LATEST" ]; then
    LAST_MONTH_RUN=$(date -r "$(stat -f %m "$LATEST")" +%Y-%m)
else
    LAST_MONTH_RUN="none"
fi
THIS_MONTH=$(date +%Y-%m)

echo "[catchup] 上次更新月份：$LAST_MONTH_RUN（本月 $THIS_MONTH）"

if [ "$LAST_MONTH_RUN" = "$THIS_MONTH" ]; then
    echo "[catchup] 這個月已更新過，略過。"
    exit 0
fi

# 等網路（Wi-Fi 重連通常 < 30 秒）
echo "[catchup] 等待網路連線..."
for i in $(seq 1 30); do
    if ping -c 1 -W 2000 1.1.1.1 >/dev/null 2>&1; then
        echo "[catchup] 網路 OK（嘗試 $i 次）"
        break
    fi
    sleep 2
done

echo "[catchup] 開始補跑..."
exec ./主流程.sh --auto
