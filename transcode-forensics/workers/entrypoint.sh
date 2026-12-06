#!/bin/sh
# 启动两路样例转码进程的看护脚本（实际逻辑在 supervisor.py）。
# 保留该入口以兼容 docker-compose 的 command 与 run-local.sh。
set -u

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 -u "$HERE/supervisor.py"
