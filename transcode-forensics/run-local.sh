#!/usr/bin/env bash
# 无 Docker 环境下的本机联调入口（生产交付仍以 docker-compose.yml 为准）。
# 用法：./run-local.sh [数据目录]
# 限额相关环境变量（可直接传给脚本）：
#   RESTART_LIMIT=3 RESTART_WINDOW=8 RESERVE_FOR_RUNNING=0
set -eu

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
DATA_DIR="${1:-$ROOT_DIR/data}"
mkdir -p "$DATA_DIR"
export FORENSICS_DATA_DIR="$DATA_DIR"
export WORKER_NAMES="${WORKER_NAMES:-worker1 worker2}"
export WORKER_INTERVAL="${WORKER_INTERVAL:-0.2}"
export RESTART_LIMIT="${RESTART_LIMIT:-3}"
export RESTART_WINDOW="${RESTART_WINDOW:-8}"
export RESERVE_FOR_RUNNING="${RESERVE_FOR_RUNNING:-0}"

cleanup() {
  for n in $WORKER_NAMES; do
    pidfile="$DATA_DIR/$n.pid"
    [ -f "$pidfile" ] && kill -CONT "$(cat "$pidfile")" 2>/dev/null || true
    [ -f "$pidfile" ] && kill "$(cat "$pidfile")" 2>/dev/null || true
  done
  [ -n "${SUP_PID:-}" ] && kill "$SUP_PID" 2>/dev/null || true
}
trap cleanup EXIT

WORKER_SCRIPT="$ROOT_DIR/workers/sample_worker.py" \
  python3 -u "$ROOT_DIR/workers/supervisor.py" &
SUP_PID=$!

# 等两个 pid 文件就绪
for i in $(seq 1 80); do
  [ -f "$DATA_DIR/worker1.pid" ] && [ -f "$DATA_DIR/worker2.pid" ] && break
  sleep 0.1
done

PORT="${PORT:-8000}" python3 "$ROOT_DIR/web/app.py"
