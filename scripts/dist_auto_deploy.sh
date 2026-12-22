#!/bin/bash
# ==========================================================
# 统一账户认证服务 - dist 分支自动同步部署（Linux / Windows）
# ==========================================================
# 功能：
#   1. 检查远端 dist 分支是否有变更
#   2. 有变更则更新代码到脚本所在目录（可用 DEPLOY_DIR 覆盖）
#   3. 更新完成后执行 install.sh（Windows 下优先 install.ps1 / install.bat）
#   4. 注册开机自动运行服务，每 5 分钟执行一次：
#        Linux   -> systemd timer（无 systemd 时降级 cron）
#        Windows -> 任务计划程序（SYSTEM 账户，无需登录）
#
# 用法：
#   bash dist_auto_deploy.sh                      # 执行一次同步
#   bash dist_auto_deploy.sh --run                # 同无参数（供定时任务调用）
#   sudo bash dist_auto_deploy.sh --install-service    # 注册开机自动运行服务
#   sudo bash dist_auto_deploy.sh --uninstall-service  # 卸载开机自动运行服务
#   bash dist_auto_deploy.sh --help
#
# Windows 请在“管理员身份”的 Git Bash 中执行 --install-service。
#
# 可通过环境变量覆盖：
#   DIST_REPO_URL   仓库地址，默认 https://gitee.com/wordy_huang/uais.git
#   DIST_BRANCH     分支名，默认 dist
#   DEPLOY_DIR      代码更新目录，默认脚本所在目录
#   SKIP_INSTALL    设为 1 时只更新代码，不执行安装脚本
#   INSTALL_COMMAND 自定义安装命令（在 DEPLOY_DIR 下以 bash -c 执行）
# ==========================================================

set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_DIR="${DEPLOY_DIR:-$SCRIPT_DIR}"
REPO_URL="${DIST_REPO_URL:-https://gitee.com/wordy_huang/uais.git}"
BRANCH="${DIST_BRANCH:-dist}"
SKIP_INSTALL="${SKIP_INSTALL:-0}"

SERVICE_NAME="unified-auth-dist-sync"
WINDOWS_TASK_NAME="UnifiedAuthDistAutoDeploy"

IS_WINDOWS=0
case "$(uname -s 2>/dev/null || echo unknown)" in
    MINGW*|MSYS*|CYGWIN*) IS_WINDOWS=1 ;;
esac

if [ "$IS_WINDOWS" = "1" ]; then
    # 任务计划程序直接拉起 bash.exe 时 PATH 可能不完整，补齐 Git Bash 工具目录
    export PATH="${PATH}:/usr/bin:/bin:/cmd:/mingw64/bin:/usr/local/bin"
fi

STATE_DIR="${DEPLOY_DIR}/.dist_sync"
CACHE_DIR="${STATE_DIR}/repo"
SHA_FILE="${STATE_DIR}/last_sha"
LOG_DIR="${DEPLOY_DIR}/logs"
LOG_FILE="${LOG_DIR}/dist_auto_deploy.log"
LOCK_DIR="${STATE_DIR}/deploy.lock"
LOCK_HELD=0

usage() {
    cat <<'HELP'
用法：bash dist_auto_deploy.sh [选项]

选项：
  --run                执行一次同步（默认行为，供定时任务调用）
  --install-service    注册开机自动运行服务（每 5 分钟执行一次）
  --uninstall-service  卸载开机自动运行服务
  -h, --help           显示本帮助

环境变量：
  DIST_REPO_URL        仓库地址，默认 https://gitee.com/wordy_huang/uais.git
  DIST_BRANCH          分支名，默认 dist
  DEPLOY_DIR           代码更新目录，默认脚本所在目录
  SKIP_INSTALL         设为 1 时只更新代码，不执行安装脚本
  INSTALL_COMMAND      自定义安装命令
HELP
}

fail() {
    echo "错误: $*" >&2
    exit 1
}

log() {
    local message="[$(date '+%Y-%m-%d %H:%M:%S')] $*"
    echo "$message"
    echo "$message" >> "$LOG_FILE"
}

on_error() {
    local code=$?
    log "执行失败（exit=$code）"
    exit "$code"
}

release_lock() {
    if [ "$LOCK_HELD" = "1" ]; then
        rm -f "${LOCK_DIR}/pid" 2>/dev/null || true
        rmdir "$LOCK_DIR" 2>/dev/null || true
        LOCK_HELD=0
    fi
}

acquire_lock() {
    if mkdir "$LOCK_DIR" 2>/dev/null; then
        printf '%s\n' "$$" > "${LOCK_DIR}/pid"
        LOCK_HELD=1
        return 0
    fi

    local holder=""
    holder="$(cat "${LOCK_DIR}/pid" 2>/dev/null || true)"
    if [ -n "$holder" ] && kill -0 "$holder" 2>/dev/null; then
        return 1
    fi

    # 清理上次异常退出残留的锁
    rm -f "${LOCK_DIR}/pid" 2>/dev/null || true
    rmdir "$LOCK_DIR" 2>/dev/null || true
    if mkdir "$LOCK_DIR" 2>/dev/null; then
        printf '%s\n' "$$" > "${LOCK_DIR}/pid"
        LOCK_HELD=1
        return 0
    fi
    return 1
}

# 以 SYSTEM 等账户运行时避免 git 的 dubious ownership 拦截
git_cmd() {
    git -c safe.directory='*' "$@"
}

to_windows_path() {
    if command -v cygpath >/dev/null 2>&1; then
        cygpath -m "$1"
    else
        printf '%s\n' "$1"
    fi
}

run_install() {
    if [ "$SKIP_INSTALL" = "1" ]; then
        log "SKIP_INSTALL=1，跳过安装脚本"
        return 0
    fi

    if [ -n "${INSTALL_COMMAND:-}" ]; then
        log "执行自定义安装命令: ${INSTALL_COMMAND}"
        ( cd "$DEPLOY_DIR" && bash -c "$INSTALL_COMMAND" )
        return 0
    fi

    if [ "$IS_WINDOWS" = "1" ] && [ -f "${DEPLOY_DIR}/install.ps1" ]; then
        log "执行 install.ps1"
        ( cd "$DEPLOY_DIR" && powershell.exe -NoProfile -ExecutionPolicy Bypass -File install.ps1 )
        return 0
    fi

    if [ "$IS_WINDOWS" = "1" ] && [ -f "${DEPLOY_DIR}/install.bat" ]; then
        log "执行 install.bat"
        ( cd "$DEPLOY_DIR" && cmd.exe //c install.bat )
        return 0
    fi

    [ -f "${DEPLOY_DIR}/install.sh" ] || { log "未找到 ${DEPLOY_DIR}/install.sh"; return 1; }
    log "执行 install.sh"
    ( cd "$DEPLOY_DIR" && bash ./install.sh )
}

sync_once() {
    mkdir -p "$STATE_DIR" "$LOG_DIR"

    export GIT_TERMINAL_PROMPT=0

    if ! acquire_lock; then
        log "已有同步任务在运行，本次跳过"
        return 0
    fi

    log "检查远端分支 ${BRANCH}"

    local remote_sha=""
    if ! remote_sha="$(git_cmd ls-remote "$REPO_URL" "refs/heads/${BRANCH}" 2>/dev/null | awk 'NR==1 {print $1}')"; then
        log "无法获取远端分支 ${BRANCH}，请检查网络或仓库地址"
        return 1
    fi
    if [ -z "$remote_sha" ]; then
        log "远端分支 ${BRANCH} 不存在或为空，请检查仓库地址"
        return 1
    fi

    local last_sha=""
    if [ -f "$SHA_FILE" ]; then
        last_sha="$(cat "$SHA_FILE" 2>/dev/null || true)"
    fi

    if [ "$remote_sha" = "$last_sha" ]; then
        log "无变更（${remote_sha:0:8}），跳过更新"
        return 0
    fi

    log "检测到变更：${last_sha:0:8} -> ${remote_sha:0:8}"

    if [ ! -d "${CACHE_DIR}/.git" ]; then
        mkdir -p "$CACHE_DIR"
        git_cmd -C "$CACHE_DIR" init -q
    fi
    git_cmd -C "$CACHE_DIR" fetch --depth 1 "$REPO_URL" "refs/heads/${BRANCH}" >/dev/null 2>&1
    git_cmd -C "$CACHE_DIR" checkout -qf --detach FETCH_HEAD >/dev/null 2>&1
    git_cmd -C "$CACHE_DIR" clean -qfdx

    # 只导出分支内受版本控制的文件，覆盖更新到目标目录，
    # 不会触碰 .env、logs、.dist_sync 以及当前脚本
    log "更新代码到 ${DEPLOY_DIR}"
    git_cmd -C "$CACHE_DIR" archive --format=tar HEAD | tar -x -C "$DEPLOY_DIR"

    run_install

    # 只有安装脚本执行成功才记录本次提交，失败时下次仍会重试
    printf '%s\n' "$remote_sha" > "${SHA_FILE}.tmp"
    mv "${SHA_FILE}.tmp" "$SHA_FILE"
    log "更新完成（${remote_sha:0:8}）"
}

install_service_linux() {
    local service_file="/etc/systemd/system/${SERVICE_NAME}.service"
    local timer_file="/etc/systemd/system/${SERVICE_NAME}.timer"
    local cron_file="/etc/cron.d/${SERVICE_NAME}"
    local deploy_script="${SCRIPT_DIR}/dist_auto_deploy.sh"

    [ "$(id -u)" = "0" ] || fail "请使用 root 执行（sudo bash dist_auto_deploy.sh --install-service）"

    if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
        cat > "$service_file" <<EOF
[Unit]
Description=Unified Auth dist branch auto deploy
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/bin/bash "${deploy_script}" --run
TimeoutStartSec=30min
EOF

        cat > "$timer_file" <<EOF
[Unit]
Description=Run Unified Auth dist auto deploy every 5 minutes

[Timer]
OnBootSec=1min
OnUnitActiveSec=5min
AccuracySec=30s
Persistent=true
Unit=${SERVICE_NAME}.service

[Install]
WantedBy=timers.target
EOF

        systemctl daemon-reload
        systemctl enable --now "${SERVICE_NAME}.timer"
        echo "已安装并启动 systemd 定时任务：${SERVICE_NAME}.timer（开机启动，每 5 分钟执行一次）"
        echo "手动立即执行一次：systemctl start ${SERVICE_NAME}.service"
        echo "查看下次执行时间：systemctl list-timers ${SERVICE_NAME}.timer"
        echo "查看执行日志：journalctl -u ${SERVICE_NAME}.service -n 50"
    else
        mkdir -p "${SCRIPT_DIR}/logs"
        cat > "$cron_file" <<EOF
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/sbin:/bin:/usr/sbin:/usr/bin
*/5 * * * * root /bin/bash "${deploy_script}" --run >> "${SCRIPT_DIR}/logs/dist_auto_deploy.log" 2>&1
EOF
        chmod 644 "$cron_file"
        echo "未检测到 systemd，已写入 cron 任务：${cron_file}（每 5 分钟执行一次）"
        command -v systemctl >/dev/null 2>&1 && systemctl start crond >/dev/null 2>&1 || true
    fi
}

install_service_windows() {
    local deploy_script="${SCRIPT_DIR}/dist_auto_deploy.sh"
    local bash_win=""
    local script_win=""
    local task_command=""

    [ -f "$deploy_script" ] || fail "未找到 ${deploy_script}"

    local is_admin=""
    is_admin="$(powershell.exe -NoProfile -Command "([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)" 2>/dev/null | tr -d '\r')"
    [ "$is_admin" = "True" ] || fail "请以管理员身份运行 Git Bash 后执行 --install-service"

    bash_win="$(to_windows_path "$BASH")"
    script_win="$(to_windows_path "$deploy_script")"
    task_command="\"${bash_win}\" \"${script_win}\" --run"

    if ! MSYS_NO_PATHCONV=1 schtasks.exe /Create \
        /TN "$WINDOWS_TASK_NAME" \
        /TR "$task_command" \
        /SC MINUTE /MO 5 \
        /RU SYSTEM /RL HIGHEST \
        /F >/dev/null; then
        fail "创建 Windows 计划任务失败，请确认已以管理员身份运行"
    fi

    echo "已安装 Windows 计划任务：${WINDOWS_TASK_NAME}（SYSTEM 账户，开机后每 5 分钟执行一次）"
    echo "立即执行一次：schtasks /Run /TN ${WINDOWS_TASK_NAME}"
    echo "查看任务状态：schtasks /Query /TN ${WINDOWS_TASK_NAME} /FO LIST"
    echo "查看日志文件：${LOG_FILE}"
}

install_service() {
    if [ "$IS_WINDOWS" = "1" ]; then
        install_service_windows
    else
        install_service_linux
    fi
}

uninstall_service_linux() {
    local service_file="/etc/systemd/system/${SERVICE_NAME}.service"
    local timer_file="/etc/systemd/system/${SERVICE_NAME}.timer"
    local cron_file="/etc/cron.d/${SERVICE_NAME}"

    [ "$(id -u)" = "0" ] || fail "请使用 root 执行（sudo bash dist_auto_deploy.sh --uninstall-service）"

    if command -v systemctl >/dev/null 2>&1 && [ -f "$timer_file" ]; then
        systemctl disable --now "${SERVICE_NAME}.timer" >/dev/null 2>&1 || true
        systemctl stop "${SERVICE_NAME}.service" >/dev/null 2>&1 || true
        rm -f "$service_file" "$timer_file"
        systemctl daemon-reload
        echo "已卸载 systemd 定时任务 ${SERVICE_NAME}"
    fi
    if [ -f "$cron_file" ]; then
        rm -f "$cron_file"
        echo "已卸载 cron 任务 ${SERVICE_NAME}"
    fi
}

uninstall_service_windows() {
    local is_admin=""
    is_admin="$(powershell.exe -NoProfile -Command "([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)" 2>/dev/null | tr -d '\r')"
    [ "$is_admin" = "True" ] || fail "请以管理员身份运行 Git Bash 后执行 --uninstall-service"

    if MSYS_NO_PATHCONV=1 schtasks.exe /Query /TN "$WINDOWS_TASK_NAME" >/dev/null 2>&1; then
        MSYS_NO_PATHCONV=1 schtasks.exe /Delete /TN "$WINDOWS_TASK_NAME" /F >/dev/null
        echo "已卸载 Windows 计划任务 ${WINDOWS_TASK_NAME}"
    else
        echo "Windows 计划任务 ${WINDOWS_TASK_NAME} 不存在，无需卸载"
    fi
}

uninstall_service() {
    if [ "$IS_WINDOWS" = "1" ]; then
        uninstall_service_windows
    else
        uninstall_service_linux
    fi
}

main() {
    local action="run"
    case "${1:-}" in
        ""|--run) action="run" ;;
        --install-service) action="install-service" ;;
        --uninstall-service) action="uninstall-service" ;;
        -h|--help) usage; exit 0 ;;
        *) echo "未知参数: $1" >&2; usage; exit 1 ;;
    esac
    [ $# -le 1 ] || fail "参数过多，用法见 --help"

    mkdir -p "$STATE_DIR" "$LOG_DIR"

    case "$action" in
        run)
            trap on_error ERR
            trap release_lock EXIT
            sync_once
            ;;
        install-service)
            install_service
            ;;
        uninstall-service)
            uninstall_service
            ;;
    esac
}

main "$@"
