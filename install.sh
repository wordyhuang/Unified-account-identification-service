#!/usr/bin/env bash
# 统一账户认证服务 - Linux 安装维护入口
# 用法：bash install.sh [选项]（所有依赖安装和运行均使用项目根目录 .venv）
# LinITOM 维护中心调用时自动读取 APP_RELEASE_DIR / APP_SHARED_DIR，成功输出 INSTALL_COMPLETE
set -e
export PYTHONIOENCODING=utf-8
cd "$(dirname "$0")"
PY_BIN=""
for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1 && \
        "$candidate" -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >/dev/null 2>&1; then
        PY_BIN="$candidate"
        break
    fi
done
if [ -z "$PY_BIN" ]; then
    echo "[FAIL] 未找到 Python 3.8+，请先安装 Python 后重试" >&2
    exit 1
fi
VENV_PYTHON=".venv/bin/python"
if [ ! -x "$VENV_PYTHON" ]; then
    echo "[准备] 未发现本地虚拟环境 .venv，正在创建..."
    "$PY_BIN" -m venv .venv || {
        echo "[FAIL] 创建本地虚拟环境 .venv 失败（Ubuntu 可先执行 apt install -y python3-venv）" >&2
        exit 1
    }
    echo "[OK] 本地虚拟环境 .venv 创建完成"
fi
echo "[执行] 使用本地 .venv Python 执行安装维护：$VENV_PYTHON"
exec "$VENV_PYTHON" install.py "$@"
