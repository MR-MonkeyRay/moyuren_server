#!/bin/sh
set -e

# 兼容 MOYUREN_SERVER_* 标准配置变量与旧版短变量名
PORT=${MOYUREN_SERVER_PORT:-${SERVER_PORT:-8000}}
HOST=${MOYUREN_SERVER_HOST:-${SERVER_HOST:-0.0.0.0}}

# 默认以 root 进入入口脚本：先修正宿主机挂载目录属主，再用 gosu 降权至 appuser 运行
if [ "$(id -u)" = "0" ]; then
    mkdir -p /app/cache /app/logs
    chown -R appuser:appuser /app/cache /app/logs

    if [ $# -gt 0 ]; then
        exec gosu appuser "$@"
    fi

    echo "Starting Moyuren API on ${HOST}:${PORT}..."
    exec gosu appuser uvicorn app.main:app --host "${HOST}" --port "${PORT}"
fi

# 显式使用 --user 指定非 root 用户启动时，跳过 chown 直接运行（需宿主机提前授好挂载目录权限）
if [ $# -gt 0 ]; then
    exec "$@"
fi

echo "Starting Moyuren API on ${HOST}:${PORT}..."
exec uvicorn app.main:app --host "${HOST}" --port "${PORT}"
