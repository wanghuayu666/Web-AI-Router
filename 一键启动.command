#!/bin/bash
# Web AI Router macOS 一键启动脚本
# - 代码：本文件夹；数据：~/.webai-router；默认端口：18865
HERE="$(cd "$(dirname "$0")" && pwd)"
DATA="$HOME/.webai-router"
PORT="${WEBAI_PORT:-18865}"
PY="$(command -v python3 || echo /usr/bin/python3)"

mkdir -p "$DATA"
pkill -f "$HERE/router/router.py" 2>/dev/null || true
sleep 0.4

nohup "$PY" "$HERE/router/router.py" --port "$PORT" --data-dir "$DATA" >> "$DATA/router.log" 2>&1 </dev/null &
disown 2>/dev/null || true

for i in $(seq 1 30); do
  lsof -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1 && break
  sleep 0.3
done

open "http://127.0.0.1:$PORT/"

# 服务已脱离终端在后台常驻，自动关闭本次弹出的终端窗口
(sleep 0.3 && osascript -e 'tell application "Terminal" to close (every window whose name contains "一键启动") saving no' >/dev/null 2>&1) &
exit 0
