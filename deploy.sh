#!/usr/bin/env bash
# 统一账户认证服务 - Linux 一键部署入口（由 deploy.py 实现，幂等，可重复执行）
# 用法：bash deploy.sh [选项]，可用选项见 python3 deploy.py --help
set -e
cd "$(dirname "$0")"
if command -v python3 >/dev/null 2>&1 && python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >/dev/null 2>&1; then
    exec python3 deploy.py "$@"
elif command -v python >/dev/null 2>&1 && python -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >/dev/null 2>&1; then
    exec python deploy.py "$@"
else
    echo "未找到 Python 3.8+，请先安装 Python 后重试" >&2
    exit 1
fi
