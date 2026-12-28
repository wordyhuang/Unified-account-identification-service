#!/bin/bash
# ==========================================================
# 统一账户认证服务 - 一键安装脚本（Linux / 宝塔面板）
# ==========================================================
# 用途：代码拷贝到服务器后，执行本脚本一次即可完成：
#   创建虚拟环境 -> 安装依赖 -> 生成 .env -> 数据库迁移
#   -> 初始化基础数据 -> 收集静态文件 -> 目录授权 -> 启动服务
#
# 用法：
#   bash install.sh
#   bash install.sh --db-mysql --db-name unified_auth --db-user unified_auth --db-password '你的密码'
#   bash install.sh --host auth.example.com --port 8001
#   bash install.sh --venv /www/wwwroot/unified_auth/venv
#   bash install.sh --skip-deps --no-service   # 已装过依赖，仅重新初始化
#
# 可选参数：
#   --host <域名[,域名]>  写入 ALLOWED_HOSTS，默认 *
#   --db-mysql            使用 MySQL（不带参数且无终端交互时默认 SQLite）
#   --db-sqlite           使用 SQLite
#   --db-name <值>        MySQL 数据库名
#   --db-user <值>        MySQL 用户名
#   --db-password <值>    MySQL 密码
#   --db-host <值>        MySQL 地址，默认 127.0.0.1
#   --db-port <值>        MySQL 端口，默认 3306
#   --port <端口>         Gunicorn 监听端口，默认 8001
#   --venv <目录>         指定虚拟环境目录（默认优先检测运行中服务使用的虚拟环境）
#   --skip-deps           跳过依赖安装
#   --no-service          完成初始化后不启动服务
#   --force-env           重新生成 .env（原文件自动备份）
#   -h, --help            显示帮助
# ==========================================================

set -o pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR" || { echo "无法进入项目目录: $APP_DIR"; exit 1; }

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

log_title() { echo -e "\n${YELLOW}$*${NC}"; }
log_ok() { echo -e "  ${GREEN}✓${NC} $*"; }
log_warn() { echo -e "  ${YELLOW}⚠${NC} $*"; }
fail() { echo -e "  ${RED}✗ $*${NC}"; exit 1; }

usage() {
    cat <<'HELP'
用法：bash install.sh [选项]

选项：
  --host <域名[,域名]>  写入 ALLOWED_HOSTS，默认 *
  --db-mysql            使用 MySQL（不带参数且无终端交互时默认 SQLite）
  --db-sqlite           使用 SQLite
  --db-name <值>        MySQL 数据库名，默认 unified_auth
  --db-user <值>        MySQL 用户名，默认 unified_auth
  --db-password <值>    MySQL 密码（MySQL 模式必填）
  --db-host <值>        MySQL 地址，默认 127.0.0.1
  --db-port <值>        MySQL 端口，默认 3306
  --port <端口>         Gunicorn 监听端口，默认 8001
  --venv <目录>         指定虚拟环境目录（默认优先检测运行中服务使用的虚拟环境）
  --skip-deps           跳过依赖安装
  --no-service          完成初始化后不启动服务
  --force-env           重新生成 .env（原文件自动备份）
  -h, --help            显示本帮助
HELP
}

HOST_ARG=""
DB_TYPE=""
DB_NAME_ARG=""
DB_USER_ARG=""
DB_PASSWORD_ARG=""
DB_HOST_ARG=""
DB_PORT_ARG=""
DB_PASSWORD_FROM_ARG=0
APP_PORT="8001"
SKIP_DEPS=0
NO_SERVICE=0
FORCE_ENV=0
VENV_ARG="${VENV_DIR:-}"

while [ $# -gt 0 ]; do
    case "$1" in
        --host) HOST_ARG="$2"; shift 2 ;;
        --db-mysql) DB_TYPE="mysql"; shift ;;
        --db-sqlite) DB_TYPE="sqlite"; shift ;;
        --db-name) DB_NAME_ARG="$2"; shift 2 ;;
        --db-user) DB_USER_ARG="$2"; shift 2 ;;
        --db-password) DB_PASSWORD_ARG="$2"; DB_PASSWORD_FROM_ARG=1; shift 2 ;;
        --db-host) DB_HOST_ARG="$2"; shift 2 ;;
        --db-port) DB_PORT_ARG="$2"; shift 2 ;;
        --port) APP_PORT="$2"; shift 2 ;;
        --venv) VENV_ARG="$2"; shift 2 ;;
        --skip-deps) SKIP_DEPS=1; shift ;;
        --no-service) NO_SERVICE=1; shift ;;
        --force-env) FORCE_ENV=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "未知参数: $1"; usage; exit 1 ;;
    esac
done

mkdir -p "$APP_DIR/logs"
INSTALL_LOG="$APP_DIR/logs/install_$(date +%Y%m%d_%H%M%S).log"
exec > >(tee -a "$INSTALL_LOG") 2>&1

echo -e "${CYAN}==========================================${NC}"
echo -e "${CYAN}  统一账户认证服务 - 一键安装${NC}"
echo -e "${CYAN}==========================================${NC}"
echo -e "项目目录: ${APP_DIR}"
echo -e "安装日志: ${INSTALL_LOG}"

# 写 .env 配置项（存在则替换，不存在则追加）
set_env() {
    local key="$1"
    local value="$2"
    KEY="$key" VALUE="$value" ENV_FILE="$APP_DIR/.env" "$PYTHON" - <<'PY'
import os
import re

path = os.environ["ENV_FILE"]
key = os.environ["KEY"]
value = os.environ["VALUE"]

with open(path, encoding="utf-8") as f:
    lines = f.read().splitlines()

pattern = re.compile(r"^{}=".format(re.escape(key)))
found = False
for index, line in enumerate(lines):
    if pattern.match(line):
        lines[index] = "{}={}".format(key, value)
        found = True
        break
if not found:
    lines.append("{}={}".format(key, value))

with open(path, "w", encoding="utf-8") as f:
    f.write("\n".join(lines) + "\n")
PY
}

# --------------------------------------------------
log_title "[1/8] 检查 Python 环境"
PY_BIN=""
for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1 &&
        "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' 2>/dev/null; then
        PY_BIN="$candidate"
        break
    fi
done
[ -n "$PY_BIN" ] || fail "未找到 Python 3.8+，请先安装（宝塔：软件商店 -> Python 管理器）"
log_ok "Python: $("$PY_BIN" --version 2>&1)"

# --------------------------------------------------
log_title "[2/8] 准备虚拟环境"
detect_runtime_venv() {
    local cmd exe candidate
    while IFS= read -r cmd; do
        cmd="${cmd#"${cmd%%[![:space:]]*}"}"
        case "$cmd" in
            *gunicorn*config.wsgi:application*) ;;
            *) continue ;;
        esac
        exe="${cmd%% *}"
        case "$exe" in
            */bin/gunicorn)
                candidate="$(cd "$(dirname "$exe")/.." 2>/dev/null && pwd || true)"
                if [ -n "$candidate" ] && [ -x "$candidate/bin/python" ]; then
                    printf '%s\n' "$candidate"
                    return 0
                fi
                ;;
        esac
    done < <(ps -eo args= 2>/dev/null || true)

    if [ -f /etc/systemd/system/unified_auth.service ]; then
        exe="$(grep -E '^ExecStart=' /etc/systemd/system/unified_auth.service 2>/dev/null | head -1 | sed -E 's/^ExecStart=([^ ]+).*/\1/')"
        case "$exe" in
            */bin/gunicorn)
                candidate="$(cd "$(dirname "$exe")/.." 2>/dev/null && pwd || true)"
                if [ -n "$candidate" ] && [ -x "$candidate/bin/python" ]; then
                    printf '%s\n' "$candidate"
                    return 0
                fi
                ;;
        esac
    fi
    return 1
}

VENV_DIR=""
VENV_TARGETS=()
if [ -n "$VENV_ARG" ]; then
    [ -x "${VENV_ARG}/bin/python" ] || fail "指定的虚拟环境不可用: ${VENV_ARG}"
    VENV_DIR="$(cd "$VENV_ARG" && pwd)"
    VENV_TARGETS=("$VENV_DIR")
    log_ok "使用指定虚拟环境: ${VENV_DIR}"
elif VENV_DIR="$(detect_runtime_venv)"; then
    VENV_TARGETS=("$VENV_DIR")
    log_ok "检测到运行中服务使用的虚拟环境: ${VENV_DIR}"
else
    VENV_DIR=""
    for candidate in "${APP_DIR}/.venv" "${APP_DIR}/venv" "${APP_DIR}/../venv"; do
        if [ -x "${candidate}/bin/python" ]; then
            resolved="$(cd "$candidate" && pwd)"
            duplicate=0
            for existing in "${VENV_TARGETS[@]}"; do
                [ "$existing" = "$resolved" ] && duplicate=1 && break
            done
            [ "$duplicate" -eq 1 ] || VENV_TARGETS+=("$resolved")
        fi
    done
    if [ "${#VENV_TARGETS[@]}" -gt 0 ]; then
        VENV_DIR="${VENV_TARGETS[0]}"
        if [ "${#VENV_TARGETS[@]}" -gt 1 ]; then
            log_warn "检测到多个虚拟环境: ${VENV_TARGETS[*]}，将逐一校验并安装依赖"
        fi
    fi
fi
if [ -z "$VENV_DIR" ]; then
    echo "  创建虚拟环境: ${APP_DIR}/venv"
    "$PY_BIN" -m venv "${APP_DIR}/venv" ||
        fail "虚拟环境创建失败，请先安装 venv 模块（Ubuntu: apt install -y python3-venv）"
    VENV_DIR="${APP_DIR}/venv"
    VENV_TARGETS=("$VENV_DIR")
fi
PYTHON="${VENV_DIR}/bin/python"
[ -x "$PYTHON" ] || fail "虚拟环境不可用: ${VENV_DIR}"
log_ok "虚拟环境: ${VENV_DIR}"

verify_requirements() {
    local target_python="$1"
    MISSING_DEPS="$("$target_python" - "${APP_DIR}/requirements.txt" <<'PY'
import importlib.metadata as metadata
import re
import sys

missing = []
with open(sys.argv[1], encoding="utf-8") as handle:
    for raw in handle:
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        name = re.split(r"[<>=!~;\[\s]", line, 1)[0].strip()
        if not name:
            continue
        try:
            metadata.version(name)
        except metadata.PackageNotFoundError:
            missing.append(name)
print(", ".join(missing))
PY
)"
    [ -z "$MISSING_DEPS" ]
}

# --------------------------------------------------
log_title "[3/8] 安装依赖"
if [ "$SKIP_DEPS" -eq 1 ]; then
    log_warn "已指定 --skip-deps，跳过依赖安装"
    for target in "${VENV_TARGETS[@]}"; do
        if ! verify_requirements "${target}/bin/python"; then
            log_warn "虚拟环境 ${target} 缺少依赖: ${MISSING_DEPS}"
        fi
    done
else
    for target in "${VENV_TARGETS[@]}"; do
        target_python="${target}/bin/python"
        if [ "${#VENV_TARGETS[@]}" -gt 1 ]; then
            log_ok "校验并安装依赖: ${target}"
        fi
        "$target_python" -m pip install --upgrade pip >/dev/null 2>&1 ||
            log_warn "pip 升级失败，继续使用当前版本"
        if ! "$target_python" -m pip install -r "${APP_DIR}/requirements.txt"; then
            log_warn "依赖安装失败，尝试单独安装 cryptography 后重试"
            "$target_python" -m pip install --upgrade pip >/dev/null 2>&1 || true
            "$target_python" -m pip install cryptography==42.0.5 ||
                fail "cryptography 安装失败，请先安装编译环境（Ubuntu: apt install -y python3-dev build-essential）"
            "$target_python" -m pip install -r "${APP_DIR}/requirements.txt" ||
                fail "依赖安装失败，请检查服务器网络或更换 pip 源"
        fi
        if ! verify_requirements "$target_python"; then
            fail "依赖校验失败，虚拟环境 ${target} 仍缺少: ${MISSING_DEPS}（请检查 pip 源或是否使用了正确的 --venv）"
        fi
    done
    log_ok "依赖安装完成并通过校验"
fi

# --------------------------------------------------
log_title "[4/8] 生成配置文件 .env"
mkdir -p "${APP_DIR}/logs" "${APP_DIR}/static" "${APP_DIR}/media"
ENV_FILE="${APP_DIR}/.env"
ENV_CREATED=0
ADMIN_PASSWORD=""

if [ -f "$ENV_FILE" ] && [ "$FORCE_ENV" -eq 0 ]; then
    log_ok ".env 已存在，沿用现有配置"
    if [ -n "$HOST_ARG" ]; then
        log_warn "已有 .env，忽略 --host 参数；如需修改域名请直接编辑 .env 中的 ALLOWED_HOSTS"
    fi
    if grep -q "your-secret-key" "$ENV_FILE" 2>/dev/null; then
        log_warn "DJANGO_SECRET_KEY 仍是默认占位值，建议修改为随机密钥"
    fi
    if grep -q "your-jwt-secret-key" "$ENV_FILE" 2>/dev/null; then
        log_warn "JWT_SECRET_KEY 仍是默认占位值，建议修改为随机密钥"
    fi
    ADMIN_PASSWORD="$(grep -E '^ADMIN_INIT_PASSWORD=' "$ENV_FILE" | head -1 | cut -d= -f2-)"
    # 代码更新场景：新版 .env.example 新增的配置项不会自动写入，仅提示人工补充
    if [ -f "${APP_DIR}/.env.example" ]; then
        MISSING_KEYS=""
        while IFS='=' read -r env_key _; do
            case "$env_key" in
                ""|"#"*) continue ;;
            esac
            grep -qE "^${env_key}=" "$ENV_FILE" || MISSING_KEYS="${MISSING_KEYS} ${env_key}"
        done < "${APP_DIR}/.env.example"
        if [ -n "$MISSING_KEYS" ]; then
            log_warn "新版配置项未写入 .env:${MISSING_KEYS}（请参照 .env.example 手工补充，脚本不会覆盖现有值）"
        fi
    fi
else
    if [ -f "$ENV_FILE" ]; then
        BACKUP_FILE="${ENV_FILE}.bak.$(date +%Y%m%d%H%M%S)"
        cp -a "$ENV_FILE" "$BACKUP_FILE"
        log_warn "已备份原 .env 到 ${BACKUP_FILE}"
    fi
    [ -f "${APP_DIR}/.env.example" ] || fail "缺少 .env.example，无法生成配置文件"
    cp "${APP_DIR}/.env.example" "$ENV_FILE"
    ENV_CREATED=1

    if [ -z "$DB_TYPE" ]; then
        if [ -t 0 ]; then
            echo "  数据库类型: 1) MySQL（生产推荐） 2) SQLite（仅测试）"
            read -r -p "  请输入 1 或 2 [2]: " db_choice
            case "$db_choice" in
                1) DB_TYPE="mysql" ;;
                *) DB_TYPE="sqlite" ;;
            esac
        else
            DB_TYPE="sqlite"
        fi
    fi

    ADMIN_PASSWORD="$("$PYTHON" - <<'PY'
import secrets
import string

pool = string.ascii_letters + string.digits + "!@#%&*_-"
while True:
    password = "".join(secrets.choice(pool) for _ in range(14))
    if (any(c.isupper() for c in password)
            and any(c.islower() for c in password)
            and any(c.isdigit() for c in password)):
        print(password)
        break
PY
)"

    set_env DJANGO_SECRET_KEY "$("$PYTHON" -c 'import secrets; print(secrets.token_urlsafe(50))')"
    set_env JWT_SECRET_KEY "$("$PYTHON" -c 'import secrets; print(secrets.token_urlsafe(50))')"
    set_env FIELD_ENCRYPTION_KEY "$("$PYTHON" -c 'import secrets; print(secrets.token_hex(32))')"
    set_env ALLOW_LOCAL_SECURITY_CACHE False
    set_env DJANGO_DEBUG False
    set_env MOCK_ENABLED False
    set_env ALLOWED_HOSTS "${HOST_ARG:-*}"
    if [ -z "$HOST_ARG" ]; then
        log_warn "未指定 --host，ALLOWED_HOSTS 设为 *（接受任意域名）；上线前请改为实际域名并重启服务"
    fi
    set_env ADMIN_INIT_PASSWORD "$ADMIN_PASSWORD"
    set_env SUPERADMIN_ACCOUNTS "[{\"username\":\"admin\",\"password\":\"${ADMIN_PASSWORD}\"}]"

    if [ "$DB_TYPE" = "mysql" ]; then
        if [ -t 0 ]; then
            [ -n "$DB_NAME_ARG" ] || read -r -p "  数据库名 [unified_auth]: " DB_NAME_ARG
            [ -n "$DB_USER_ARG" ] || read -r -p "  数据库用户名 [unified_auth]: " DB_USER_ARG
            if [ -z "$DB_PASSWORD_ARG" ]; then
                read -r -s -p "  数据库密码: " DB_PASSWORD_ARG
                echo ""
            fi
            [ -n "$DB_HOST_ARG" ] || read -r -p "  数据库地址 [127.0.0.1]: " DB_HOST_ARG
            [ -n "$DB_PORT_ARG" ] || read -r -p "  数据库端口 [3306]: " DB_PORT_ARG
        fi
        DB_NAME_ARG="${DB_NAME_ARG:-unified_auth}"
        DB_USER_ARG="${DB_USER_ARG:-unified_auth}"
        DB_HOST_ARG="${DB_HOST_ARG:-127.0.0.1}"
        DB_PORT_ARG="${DB_PORT_ARG:-3306}"
        [ -n "$DB_PASSWORD_ARG" ] ||
            fail "MySQL 模式必须提供数据库密码，请使用 --db-password '你的密码' 重新执行"
        set_env DB_ENGINE "django.db.backends.mysql"
        set_env DB_NAME "$DB_NAME_ARG"
        set_env DB_USER "$DB_USER_ARG"
        set_env DB_PASSWORD "$DB_PASSWORD_ARG"
        set_env DB_HOST "$DB_HOST_ARG"
        set_env DB_PORT "$DB_PORT_ARG"
        log_ok "数据库配置: MySQL ${DB_NAME_ARG}@${DB_HOST_ARG}:${DB_PORT_ARG}"
        if [ "$DB_PASSWORD_FROM_ARG" -eq 1 ]; then
            log_warn "数据库密码通过命令行传入，会留在 shell 历史（history）；建议部署后执行 history -c 或改用交互输入"
        fi
    else
        set_env DB_ENGINE "sqlite"
        set_env DB_NAME "db.sqlite3"
        log_warn "使用 SQLite（db.sqlite3），生产环境建议改用 MySQL：重新执行并带 --db-mysql 参数"
    fi
    chmod 600 "$ENV_FILE"
    log_ok "已生成 .env（密钥与管理员密码已随机生成）"
fi

# --------------------------------------------------
log_title "[5/8] 数据库迁移"
[ -f "${APP_DIR}/manage.py" ] || fail "缺少 manage.py，请确认代码已完整拷贝到 ${APP_DIR}"
if ! "$PYTHON" manage.py migrate --noinput; then
    fail "数据库迁移失败，请检查 .env 中的数据库配置（宝塔：数据库 -> 添加数据库，字符集选 utf8mb4）"
fi
log_ok "数据库结构已同步"

# --------------------------------------------------
log_title "[6/8] 初始化基础数据"
if ! "$PYTHON" manage.py init_data; then
    fail "init_data 执行失败，请查看上方报错"
fi
log_ok "预置租户、权限、角色与管理员账户已就绪"

# --------------------------------------------------
log_title "[7/8] 收集静态文件"
if ! "$PYTHON" manage.py collectstatic --noinput >/dev/null; then
    fail "collectstatic 执行失败"
fi
log_ok "静态文件已收集到 ${APP_DIR}/static"

# --------------------------------------------------
log_title "[8/8] 目录授权与服务启动"
chmod -R 755 "${APP_DIR}/logs" "${APP_DIR}/static" "${APP_DIR}/media" 2>/dev/null || true
RUN_USER=""
if [ "$(id -u)" = "0" ]; then
    if id www >/dev/null 2>&1; then
        RUN_USER="www"
        chown -R www:www "${APP_DIR}/logs" "${APP_DIR}/static" "${APP_DIR}/media" 2>/dev/null || true
        log_ok "目录属主设置为 www"
    elif id www-data >/dev/null 2>&1; then
        RUN_USER="www-data"
        chown -R www-data:www-data "${APP_DIR}/logs" "${APP_DIR}/static" "${APP_DIR}/media" 2>/dev/null || true
        log_ok "目录属主设置为 www-data"
    fi
fi
# .env 属主需与服务运行用户一致，否则服务读不到数据库配置
if [ -n "$RUN_USER" ] && [ -f "$ENV_FILE" ]; then
    chown "${RUN_USER}:${RUN_USER}" "$ENV_FILE" 2>/dev/null || true
fi
# SQLite 模式下数据库文件需可写，否则服务启动后读写失败
if [ -n "$RUN_USER" ] && [ -f "${APP_DIR}/db.sqlite3" ]; then
    chown "${RUN_USER}:${RUN_USER}" "${APP_DIR}/db.sqlite3" 2>/dev/null || true
fi

GUNICORN="${VENV_DIR}/bin/gunicorn"

check_service_http() {
    local attempt
    for attempt in 1 2 3 4 5 6 7 8; do
        if "$PYTHON" - "$APP_PORT" <<'PY'
import sys
import urllib.error
import urllib.request

url = "http://127.0.0.1:{}/admin-panel/login/".format(sys.argv[1])
try:
    with urllib.request.urlopen(url, timeout=2) as response:
        sys.exit(0 if response.status < 500 else 1)
except urllib.error.HTTPError as exc:
    sys.exit(0 if exc.code < 500 else 1)
except Exception:
    sys.exit(1)
PY
        then
            return 0
        fi
        sleep 1
    done
    return 1
}

show_recent_error_log() {
    if [ -f "${APP_DIR}/logs/error.log" ]; then
        echo "  最近服务日志（${APP_DIR}/logs/error.log）："
        tail -n 30 "${APP_DIR}/logs/error.log" 2>/dev/null | sed 's/^/    /' || true
    fi
}

port_is_listening() {
    if command -v ss >/dev/null 2>&1 &&
        ss -ltn 2>/dev/null | awk '{print $4}' | grep -qE "[:.]${APP_PORT}$"; then
        return 0
    fi
    if command -v netstat >/dev/null 2>&1 &&
        netstat -ltn 2>/dev/null | awk '{print $4}' | grep -qE "[:.]${APP_PORT}$"; then
        return 0
    fi
    return 1
}

if [ "$NO_SERVICE" -eq 1 ]; then
    log_warn "已指定 --no-service，跳过服务启动"
elif [ ! -x "$GUNICORN" ]; then
    fail "未找到 gunicorn（${GUNICORN}），请检查虚拟环境 ${VENV_DIR} 的依赖安装"
else
    SUP_OUT="$(supervisorctl status unified_auth 2>/dev/null || true)"
    if echo "$SUP_OUT" | grep -qE 'RUNNING|STOPPED|FATAL|STARTING|BACKOFF|EXITED'; then
        if supervisorctl restart unified_auth >/dev/null 2>&1; then
            sleep 2
            if check_service_http; then
                log_ok "已通过 Supervisor 重启 unified_auth"
            else
                show_recent_error_log
                fail "Supervisor 已执行重启但服务健康检查失败（127.0.0.1:${APP_PORT} 无响应）"
            fi
        else
            show_recent_error_log
            fail "Supervisor 重启失败，请检查 unified_auth 状态"
        fi
    elif command -v systemctl >/dev/null 2>&1 && [ "$(id -u)" = "0" ]; then
        if ! systemctl is-active --quiet unified_auth 2>/dev/null && port_is_listening; then
            log_warn "端口 ${APP_PORT} 已被其他进程占用（可能由宝塔 Python 项目管理），本次跳过 systemd 启动/重启；依赖已安装到检测到的虚拟环境，请在面板重启服务使新代码生效"
        else
            SERVICE_FILE="/etc/systemd/system/unified_auth.service"
            cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=Unified Auth Service
After=network.target

[Service]
User=${RUN_USER:-root}
WorkingDirectory=${APP_DIR}
ExecStart=${GUNICORN} config.wsgi:application --bind 127.0.0.1:${APP_PORT} --workers 4 --access-logfile ${APP_DIR}/logs/access.log --error-logfile ${APP_DIR}/logs/error.log
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
            systemctl daemon-reload
            systemctl enable unified_auth >/dev/null 2>&1 || true
            if systemctl restart unified_auth; then
                sleep 2
                if check_service_http; then
                    log_ok "已通过 systemd 启动 unified_auth（127.0.0.1:${APP_PORT}）"
                else
                    show_recent_error_log
                    fail "systemd 已启动 unified_auth 但服务健康检查失败（127.0.0.1:${APP_PORT} 无响应），请执行 journalctl -u unified_auth -n 50 查看原因"
                fi
            else
                show_recent_error_log
                fail "systemd 启动失败，请执行 journalctl -u unified_auth -n 50 查看原因"
            fi
        fi
    else
        PID_FILE="${APP_DIR}/logs/gunicorn.pid"
        PORT_CONFLICT=""
        if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
            kill "$(cat "$PID_FILE")" 2>/dev/null || true
            sleep 1
        elif port_is_listening; then
            PORT_CONFLICT=1
        fi
        if [ -n "$PORT_CONFLICT" ]; then
            log_warn "端口 ${APP_PORT} 已被其他进程占用（可能由宝塔 Python 项目管理），本次跳过启动；依赖已安装到检测到的虚拟环境，请在面板重启服务使新代码生效"
        else
            GUNICORN_CMD="${GUNICORN} config.wsgi:application --bind 127.0.0.1:${APP_PORT} --workers 4 --daemon --pid ${PID_FILE} --access-logfile ${APP_DIR}/logs/access.log --error-logfile ${APP_DIR}/logs/error.log"
            if [ "$(id -u)" = "0" ] && [ -n "$RUN_USER" ]; then
                # root 执行时降权为站点用户，避免 Django 以 root 运行
                su -s /bin/bash "$RUN_USER" -c "cd ${APP_DIR} && ${GUNICORN_CMD}" >/dev/null 2>&1
            else
                nohup "$GUNICORN" config.wsgi:application --bind "127.0.0.1:${APP_PORT}" \
                    --workers 4 --daemon --pid "$PID_FILE" \
                    --access-logfile "${APP_DIR}/logs/access.log" \
                    --error-logfile "${APP_DIR}/logs/error.log" >/dev/null 2>&1
            fi
            sleep 2
            if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null && check_service_http; then
                log_ok "已后台启动 gunicorn（127.0.0.1:${APP_PORT}，PID $(cat "$PID_FILE")）"
                log_warn "当前为终端后台进程，服务器重启后不会自动恢复，请用宝塔 Supervisor 或 systemd 托管"
            else
                show_recent_error_log
                fail "gunicorn 启动失败或健康检查未通过，请查看 ${APP_DIR}/logs/error.log"
            fi
        fi
    fi
fi

# --------------------------------------------------
echo -e "\n${GREEN}==========================================${NC}"
echo -e "${GREEN}  安装完成${NC}"
echo -e "${GREEN}==========================================${NC}"
echo -e "项目目录 : ${APP_DIR}"
echo -e "虚拟环境 : ${VENV_DIR}"
echo -e "安装日志 : ${INSTALL_LOG}"
echo -e "后台地址 : http://127.0.0.1:${APP_PORT}/admin-panel/"
echo -e "管理员   : admin"
if [ -n "$ADMIN_PASSWORD" ]; then
    echo -e "管理员密码: ${ADMIN_PASSWORD}"
    [ "$ENV_CREATED" -eq 1 ] && echo -e "（该密码已写入 .env，仅本次安装生成时展示）"
else
    echo -e "管理员密码: 见 .env 中的 ADMIN_INIT_PASSWORD"
fi
echo -e ""
echo -e "后续事项："
echo -e "  1. Nginx 反向代理到 http://127.0.0.1:${APP_PORT}（静态目录 ${APP_DIR}/static）"
echo -e "  2. 配置域名与 HTTPS，并把域名填入 .env 的 ALLOWED_HOSTS"
echo -e "  3. 若使用宝塔 Python 项目 / Supervisor，启动命令："
echo -e "     ${GUNICORN} config.wsgi:application --bind 127.0.0.1:${APP_PORT} --workers 4"
echo -e "  4. 首次登录后立即修改管理员密码"
echo -e ""
# 安装日志包含本次生成的初始密码，收紧为仅属主可读
chmod 600 "$INSTALL_LOG" 2>/dev/null || true
echo -e "${YELLOW}安全提示：安装日志 ${INSTALL_LOG} 含本次生成的密码，已设为仅属主可读，请勿外传${NC}"
echo -e "${YELLOW}重新初始化：bash install.sh --skip-deps --no-service（沿用现有 .env）${NC}"
