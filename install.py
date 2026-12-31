#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一账户认证服务 - 安装维护核心脚本（由平台入口脚本调用）。

统一使用项目根目录的本地虚拟环境 .venv：
  Windows 入口：install.ps1 / install.bat
  Linux 入口  ：install.sh

本地独立部署与 LinITOM 维护中心两种运行方式：
  独立部署：直接执行 install.ps1 / install.sh，脚本完成准备并启动/重启宝塔服务。
  LinITOM ：由维护中心注入 APP_RELEASE_DIR / APP_SHARED_DIR 等环境变量调用，
            脚本读取共享目录 .env 与 SQLite 数据库、日志、media，只负责准备新版本，
            成功后单独一行输出 INSTALL_COMPLETE；默认不在脚本内重启服务，
            由维护中心切换 current 后按项目重启方式处理（service 由中心重启服务；
            script 模式需设置环境变量 UAIS_RESTART_IN_SCRIPT=1，脚本启动后输出 SERVICE_RESTARTED）。

完整闭环（幂等，可重复执行）：
  1. 检查 Python 环境
  2. 准备本地虚拟环境 .venv
  3. 在 .venv 中安装/校验 requirements.txt 依赖
  4. 生成或检查 .env
  5. 数据库迁移
  6. 初始化基础数据
  7. 收集静态文件
  8. 停止旧服务，按宝塔配置的启动命令使用 .venv 启动：
     python manage.py runserver 0.0.0.0:8010 --noreload
  每一步输出结果，最后输出步骤汇总和需要人工处理的事项。

用法：
  bash install.sh
  install.bat
  .venv/bin/python install.py --host auth.example.com --port 8010
"""
import argparse
import datetime
import hashlib
import json
import os
import platform
import re
import re
import secrets
import shutil
import signal
import string
import subprocess
import sys
from pathlib import Path

IS_WINDOWS = os.name == "nt"
APP_DIR = Path(__file__).resolve().parent
LINITOM_RELEASE_DIR = os.getenv("APP_RELEASE_DIR", "").strip()
LINITOM_SHARED_DIR = os.getenv("APP_SHARED_DIR", "").strip()
LINITOM_MODE = bool(LINITOM_RELEASE_DIR and LINITOM_SHARED_DIR)
SHARED_DIR = Path(LINITOM_SHARED_DIR).resolve() if LINITOM_MODE else APP_DIR
LINITOM_RESTART_IN_SCRIPT = os.getenv("UAIS_RESTART_IN_SCRIPT", "").strip().lower() in ("1", "true", "yes", "on")
ENV_FILE = APP_DIR / ".env"
ENV_EXAMPLE = APP_DIR / ".env.example"
REQUIREMENTS_FILE = APP_DIR / "requirements.txt"
STATE_FILE = SHARED_DIR / ".install_state.json"
LOG_DIR = SHARED_DIR / "logs" if LINITOM_MODE else APP_DIR / "logs"

USE_COLOR = sys.stdout.isatty() and not os.getenv("NO_COLOR")
if IS_WINDOWS:
    os.system("")


def _color(code, text):
    return "\033[{}m{}\033[0m".format(code, text) if USE_COLOR else text


LOG_FILE = None


class Logger:
    def __init__(self, path=None):
        self.path = path
        self.lines = []

    def _write(self, text):
        print(text, flush=True)
        self.lines.append(re.sub(r"\033\[[0-9;]*m", "", text))
        if self.path:
            try:
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(self.lines[-1] + "\n")
            except OSError:
                pass

    def title(self, text):
        self._write("\n" + _color("1;33", text))

    def info(self, text):
        self._write("  " + text)

    def ok(self, text):
        self._write("  " + _color("0;32", "[OK]") + " " + text)

    def warn(self, text):
        self._write("  " + _color("1;33", "[WARN]") + " " + text)

    def fail(self, text):
        self._write("  " + _color("0;31", "[FAIL]") + " " + text)

    def step(self, text):
        self._write(_color("0;36", "=> " + text))


log = Logger()


def validate_port(value):
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("端口必须是 1-65535 的整数")
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("端口必须是 1-65535 的整数")
    return port


def validate_restart_wait(value):
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("重启等待时间必须是 0-60 秒的数字")
    if not 0 <= seconds <= 60:
        raise argparse.ArgumentTypeError("重启等待时间必须是 0-60 秒的数字")
    return seconds


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="统一账户认证服务 - 跨平台一键安装维护（Windows / Linux，可重复执行）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  bash install.sh\n"
            "  install.bat\n"
            "  install.bat --db-mysql --db-name unified_auth --db-user unified_auth --db-password \"密码\"\n"
            "  install.bat --host auth.example.com --port 8010\n"
            "  install.bat --skip-deps --no-service\n"
            "提示：Windows cmd 中密码含 & | < > ^ % 等特殊字符时请使用双引号，或交互输入/直接写入 .env。\n"
        ),
    )
    parser.add_argument("--host", default="", help="写入 ALLOWED_HOSTS，多个用逗号分隔，默认 *")
    db_group = parser.add_mutually_exclusive_group()
    db_group.add_argument("--db-mysql", action="store_true", help="使用 MySQL（首次生成 .env 时生效）")
    db_group.add_argument("--db-sqlite", action="store_true", help="使用 SQLite（首次生成 .env 时生效）")
    parser.add_argument("--db-name", default="", help="MySQL 数据库名，默认 unified_auth")
    parser.add_argument("--db-user", default="", help="MySQL 用户名，默认 unified_auth")
    parser.add_argument("--db-password", default="", help="MySQL 密码")
    parser.add_argument("--db-host", default="", help="MySQL 地址，默认 127.0.0.1")
    parser.add_argument("--db-port", default="", help="MySQL 端口，默认 3306")
    parser.add_argument("--port", type=validate_port, default=8010, help="服务监听端口（1-65535），默认 8010")
    parser.add_argument("--skip-deps", action="store_true", help="跳过依赖安装")
    parser.add_argument("--no-service", action="store_true", help="完成初始化后不启动/重启服务（由宝塔等外部面板重启）")
    parser.add_argument(
        "--restart-wait",
        type=validate_restart_wait,
        default=3.0,
        help="停止旧服务后等待宝塔等外部管理器自动重启的秒数（0-60，默认 3）",
    )
    parser.add_argument(
        "--restart-command",
        default="",
        help="可选：宝塔项目的重启命令或脚本；提供后优先调用它完成重启并做健康检查",
    )
    parser.add_argument("--force-env", action="store_true", help="重新生成 .env（原文件自动备份，未显式指定数据库类型时保留原数据库与 Redis 配置）")
    return parser.parse_args(argv)


class InstallError(RuntimeError):
    pass


class CompletedResult:
    def __init__(self, returncode, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


def run(cmd, cwd=None, capture=False, check=True, env=None):
    """执行子命令：实时逐行输出并写入日志，返回 CompletedResult。"""
    merged_env = os.environ.copy()
    merged_env.setdefault("PYTHONIOENCODING", "utf-8")
    if env:
        merged_env.update(env)
    cmd = [str(x) for x in cmd]
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd or APP_DIR),
        env=merged_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    lines = []
    for line in proc.stdout:
        line = line.rstrip("\r\n")
        lines.append(line)
        if line.strip():
            log.info(line)
    returncode = proc.wait()
    if check and returncode != 0:
        last_line = ""
        for line in reversed(lines):
            if line.strip():
                last_line = line.strip()
                break
        message = "命令执行失败（退出码 {}）：{}".format(returncode, " ".join(cmd))
        if last_line:
            message += "；最后输出：{}".format(last_line)
        raise InstallError(message)
    return CompletedResult(returncode, "\n".join(lines))


def venv_python(venv_dir):
    if IS_WINDOWS:
        return Path(venv_dir) / "Scripts" / "python.exe"
    return Path(venv_dir) / "bin" / "python"


def local_venv_dir():
    """项目根目录固定使用本地 .venv。"""
    return APP_DIR / ".venv"


def missing_requirements(py):
    """检查 requirements.txt 中的包是否都实际安装在该 Python 环境中。"""
    if not REQUIREMENTS_FILE.exists():
        return []
    script = (
        "import importlib.metadata as metadata\n"
        "import re\n"
        "import sys\n"
        "missing = []\n"
        "with open(sys.argv[1], encoding='utf-8') as handle:\n"
        "    for raw in handle:\n"
        "        line = raw.split('#', 1)[0].strip()\n"
        "        if not line or line.startswith('-'):\n"
        "            continue\n"
        "        name = re.split(r'[<>=!~;\\[\\s]', line, 1)[0].strip()\n"
        "        if not name:\n"
        "            continue\n"
        "        try:\n"
        "            metadata.version(name)\n"
        "        except metadata.PackageNotFoundError:\n"
        "            missing.append(name)\n"
        "print(','.join(missing))\n"
    )
    try:
        proc = subprocess.run(
            [str(py), "-c", script, str(REQUIREMENTS_FILE)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return ["<依赖检测失败>"]
    if proc.returncode != 0:
        return ["<依赖检测失败>"]
    return [item for item in (proc.stdout or "").strip().split(",") if item]


def load_state():
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state):
    try:
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        log.warn("部署状态文件写入失败（不影响本次部署）：{}".format(exc))


def sha256_of(path):
    if not path.exists():
        return ""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_env(path):
    values = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def set_env(path, key, value):
    """存在则替换，不存在则追加；保留其余行与注释。"""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    pattern = re.compile(r"^{}=".format(re.escape(key)))
    replaced = False
    for index, line in enumerate(lines):
        if pattern.match(line):
            lines[index] = "{}={}".format(key, value)
            replaced = True
            break
    if not replaced:
        lines.append("{}={}".format(key, value))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _copy_file(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(str(src), str(dst))


def _link_or_copy(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        try:
            if os.path.samefile(str(src), str(dst)):
                return "linked"
        except OSError:
            pass
        try:
            dst.unlink()
        except OSError:
            pass
    if src.exists():
        try:
            os.link(str(src), str(dst))
            return "linked"
        except OSError:
            pass
        shutil.copy2(str(src), str(dst))
        return "copied"
    return "missing"


def sync_env_with_shared():
    """LinITOM 多版本模式下将 .env 持久化到共享目录，并同步到当前版本目录。"""
    if not LINITOM_MODE:
        return
    SHARED_DIR.mkdir(parents=True, exist_ok=True)
    shared_env = SHARED_DIR / ".env"
    release_env = ENV_FILE
    if not shared_env.exists():
        if release_env.exists():
            _copy_file(release_env, shared_env)
            log.info("已把版本目录 .env 保存到共享目录：{}".format(shared_env))
            return
        candidates = []
        if os.getenv("APP_CURRENT"):
            candidates.append(Path(os.getenv("APP_CURRENT")).resolve() / ".env")
        if os.getenv("APP_SOURCE_DIR"):
            candidates.append(Path(os.getenv("APP_SOURCE_DIR")).resolve() / ".env")
        for candidate in candidates:
            if candidate.is_file() and candidate.resolve() != shared_env.resolve():
                _copy_file(candidate, shared_env)
                log.info("已从旧部署目录迁移 .env 到共享目录：{}".format(candidate))
                break
    if shared_env.exists():
        if not release_env.exists():
            _copy_file(shared_env, release_env)
            log.info("已从共享目录复制 .env 到版本目录")
        else:
            try:
                if shared_env.read_bytes() != release_env.read_bytes():
                    if release_env.stat().st_mtime > shared_env.stat().st_mtime:
                        _copy_file(release_env, shared_env)
                        log.info("版本目录 .env 有更新，已同步回共享目录")
                    else:
                        _copy_file(shared_env, release_env)
                        log.info("共享目录 .env 有更新，已同步到版本目录")
            except OSError:
                _copy_file(shared_env, release_env)


def sync_sqlite_with_shared():
    """LinITOM 模式下把相对路径的 SQLite 数据库文件持久化到共享目录。"""
    if not LINITOM_MODE:
        return
    values = read_env(ENV_FILE)
    if values.get("DB_ENGINE", "") != "sqlite":
        return
    db_name = values.get("DB_NAME", "db.sqlite3").strip()
    if not db_name or db_name == ":memory:" or Path(db_name).is_absolute():
        return
    shared_db = SHARED_DIR / db_name
    release_db = APP_DIR / db_name
    shared_db.parent.mkdir(parents=True, exist_ok=True)
    if not shared_db.exists() and release_db.exists():
        _copy_file(release_db, shared_db)
        log.info("已将 SQLite 数据库迁移到共享目录：{}".format(shared_db))
    if not shared_db.exists() and not release_db.exists():
        try:
            shared_db.touch()
        except OSError as exc:
            log.warn("创建共享 SQLite 数据库文件失败：{}".format(exc))
            return
    if shared_db.exists():
        if not release_db.exists():
            status = _link_or_copy(shared_db, release_db)
            log.info("已把共享 SQLite 数据库{}到版本目录：{}".format("硬链接" if status == "linked" else "复制", release_db))
        else:
            try:
                same_file = os.path.samefile(str(shared_db), str(release_db))
            except OSError:
                same_file = False
            if not same_file:
                if release_db.stat().st_mtime > shared_db.stat().st_mtime:
                    _copy_file(release_db, shared_db)
                    log.info("版本目录 SQLite 数据库有更新，已同步回共享目录")
                _link_or_copy(shared_db, release_db)


def sync_sqlite_back_to_shared():
    """兜底同步：硬链接不可用时，把版本目录 SQLite 数据库写回共享目录。"""
    if not LINITOM_MODE:
        return
    values = read_env(ENV_FILE)
    if values.get("DB_ENGINE", "") != "sqlite":
        return
    db_name = values.get("DB_NAME", "db.sqlite3").strip()
    if not db_name or db_name == ":memory:" or Path(db_name).is_absolute():
        return
    shared_db = SHARED_DIR / db_name
    release_db = APP_DIR / db_name
    if not release_db.exists():
        return
    try:
        if shared_db.exists() and os.path.samefile(str(shared_db), str(release_db)):
            return
    except OSError:
        pass
    try:
        _copy_file(release_db, shared_db)
        log.info("已将版本目录 SQLite 数据库同步回共享目录：{}".format(shared_db))
    except OSError as exc:
        log.warn("同步 SQLite 数据库到共享目录失败：{}".format(exc))


def ensure_shared_subdir_link(name):
    """LinITOM 模式下将 media/logs 目录链接到共享目录，避免版本切换丢失数据。"""
    if not LINITOM_MODE:
        return
    shared_sub = SHARED_DIR / name
    release_sub = APP_DIR / name
    try:
        shared_sub.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log.warn("创建共享目录 {} 失败：{}".format(shared_sub, exc))
        return
    if release_sub.exists() or release_sub.is_symlink():
        return
    try:
        if IS_WINDOWS:
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(release_sub), str(shared_sub)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode != 0:
                raise OSError((proc.stderr or proc.stdout or "").strip() or "mklink 失败")
        else:
            os.symlink(str(shared_sub), str(release_sub), target_is_directory=True)
        log.info("已将版本目录 {} 链接到共享目录：{}".format(name, shared_sub))
    except OSError as exc:
        log.warn("未能将 {} 链接到共享目录（{}）；可在 LinITOM 项目的共享目录配置中填写 {}".format(name, exc, name))


def prepare_shared_layout():
    """LinITOM 版本目录模式下的共享资源准备。"""
    if not LINITOM_MODE:
        return
    SHARED_DIR.mkdir(parents=True, exist_ok=True)
    log.info("LinITOM 模式：版本目录 {}，共享目录 {}".format(APP_DIR, SHARED_DIR))
    sync_env_with_shared()
    ensure_shared_subdir_link("logs")
    ensure_shared_subdir_link("media")
    sync_sqlite_with_shared()


def step_check_python(ctx):
    if sys.version_info < (3, 8):
        raise InstallError("需要 Python 3.8+，当前版本 {}，请先升级 Python".format(platform.python_version()))
    ctx["python_ok"] = True
    log.ok("Python {}（{}）".format(platform.python_version(), sys.executable))
    log.info("操作系统: {} {}".format(platform.system(), platform.release()))
    log.info("项目目录: {}".format(APP_DIR))
    return "Python {}（{}）".format(platform.python_version(), sys.executable)


def step_prepare_venv(ctx):
    venv_dir = local_venv_dir()
    py = venv_python(venv_dir)
    if not py.exists():
        log.info("未发现本地虚拟环境，正在创建：{}".format(venv_dir))
        try:
            run([sys.executable, "-m", "venv", str(venv_dir)])
        except InstallError as exc:
            raise InstallError(
                "本地虚拟环境 .venv 创建失败：{}。Linux 请先安装 venv 模块（Ubuntu: apt install -y python3-venv）".format(exc)
            )
    else:
        log.info("使用本地虚拟环境：{}".format(venv_dir))
    if not py.exists():
        raise InstallError("本地虚拟环境不可用：{}".format(venv_dir))
    proc = run([str(py), "--version"], capture=True, check=False)
    if proc.returncode != 0:
        raise InstallError("本地虚拟环境 Python 无法执行：{}".format(py))
    ctx["venv_dir"] = venv_dir
    ctx["python"] = py
    log.ok("本地虚拟环境已就绪：{}（{}）".format(venv_dir, (proc.stdout or "").strip()))
    return "本地虚拟环境 .venv 就绪（{}）".format((proc.stdout or "").strip())


def step_install_deps(ctx):
    py = ctx["python"]
    state = load_state()
    req_hash = sha256_of(REQUIREMENTS_FILE)
    django_ok = run([str(py), "-c", "import django"], capture=True, check=False).returncode == 0
    missing = missing_requirements(py)
    deps_ok = django_ok and not missing

    if ctx["args"].skip_deps:
        if deps_ok:
            log.warn("已指定 --skip-deps，跳过依赖安装")
        else:
            log.warn("已指定 --skip-deps，但 .venv 缺少依赖：{}".format(", ".join(missing) or "django"))
        ctx["deps_changed"] = False
        return "已跳过依赖安装（--skip-deps）"

    if deps_ok and req_hash and state.get("requirements_sha256") == req_hash:
        log.ok("requirements.txt 未变化，.venv 依赖已就绪，跳过安装")
        ctx["deps_changed"] = False
        return "依赖已就绪，无需重新安装"

    if not deps_ok and req_hash and state.get("requirements_sha256") == req_hash:
        log.warn("requirements.txt 未变化，但 .venv 缺少依赖：{}，重新安装".format(", ".join(missing) or "django"))

    log.info("正在向本地 .venv 安装 Python 依赖（首次安装或依赖有更新，请耐心等待）...")
    run([str(py), "-m", "pip", "install", "--upgrade", "pip"], capture=True, check=False)
    try:
        run([str(py), "-m", "pip", "install", "-r", str(REQUIREMENTS_FILE)], capture=True)
    except InstallError:
        log.warn("依赖安装失败，尝试先单独安装 cryptography 后重试")
        run([str(py), "-m", "pip", "install", "--upgrade", "pip"], capture=True, check=False)
        try:
            run([str(py), "-m", "pip", "install", "cryptography==42.0.5"], capture=True)
            run([str(py), "-m", "pip", "install", "-r", str(REQUIREMENTS_FILE)], capture=True)
        except InstallError:
            raise InstallError(
                "依赖安装失败，请检查服务器网络或更换 pip 源；Linux 若编译失败请安装 python3-dev build-essential"
            )
    missing = missing_requirements(py)
    if missing:
        raise InstallError("依赖安装后 .venv 仍缺少：{}。请检查 pip 源或网络".format(", ".join(missing)))
    state["requirements_sha256"] = req_hash
    save_state(state)
    ctx["deps_changed"] = True
    log.ok("依赖安装完成并通过校验")
    return "依赖已安装到 .venv 并通过校验"


def generate_password(length=14):
    pool = string.ascii_letters + string.digits + "!@#%&*_-"
    while True:
        password = "".join(secrets.choice(pool) for _ in range(length))
        if (any(c.isupper() for c in password)
                and any(c.islower() for c in password)
                and any(c.isdigit() for c in password)):
            return password


def prompt_value(label, default=""):
    if not sys.stdin.isatty():
        return default
    suffix = " [{}]".format(default) if default else ""
    try:
        value = input("  {}{}: ".format(label, suffix)).strip()
    except EOFError:
        return default
    return value or default


def prompt_password(label):
    if not sys.stdin.isatty():
        return ""
    import getpass
    try:
        return getpass.getpass("  {}: ".format(label)).strip()
    except (EOFError, KeyboardInterrupt):
        return ""


def collect_manual_actions_from_env(env_values, manual_actions):
    def add(text):
        if text not in manual_actions:
            manual_actions.append(text)

    if ENV_EXAMPLE.exists() and ENV_FILE.exists():
        example_keys = []
        for raw in ENV_EXAMPLE.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key = line.split("=", 1)[0].strip()
            if key and key not in example_keys:
                example_keys.append(key)
        missing = [key for key in example_keys if key not in env_values]
        if missing:
            log.warn("新版配置项未写入 .env：{}（请参照 .env.example 手工补充，脚本不会覆盖现有值）".format(", ".join(missing)))
            add("请在 .env 中补充新增配置项：{}（参考 .env.example）".format(", ".join(missing)))

    secret_key = env_values.get("DJANGO_SECRET_KEY", "")
    if not secret_key or "your-secret-key" in secret_key or secret_key == "dev-secret-key-change-in-production":
        log.warn("DJANGO_SECRET_KEY 仍是默认/空值，请改为随机密钥")
        add("修改 .env 中的 DJANGO_SECRET_KEY 为随机密钥（python -c \"import secrets; print(secrets.token_urlsafe(50))\"）")

    jwt_key = env_values.get("JWT_SECRET_KEY", "")
    if not jwt_key or "your-jwt-secret-key" in jwt_key:
        log.warn("JWT_SECRET_KEY 仍是默认/空值，请改为随机密钥")
        add("修改 .env 中的 JWT_SECRET_KEY 为随机密钥（python -c \"import secrets; print(secrets.token_urlsafe(50))\"）")

    field_key = env_values.get("FIELD_ENCRYPTION_KEY", "")
    if not field_key or "your-64-hex" in field_key or not re.fullmatch(r"[0-9a-fA-F]{64}", field_key):
        log.warn("FIELD_ENCRYPTION_KEY 未配置或格式不正确（需 64 位十六进制）")
        add("生成并填写 FIELD_ENCRYPTION_KEY（python -c \"import secrets; print(secrets.token_hex(32))\"），更换后旧密文需重新保存应用 Secret")

    allowed = env_values.get("ALLOWED_HOSTS", "")
    if allowed.strip() == "*" or not allowed.strip():
        log.warn("ALLOWED_HOSTS 为 *，上线前请改为实际域名")
        add("修改 .env 中的 ALLOWED_HOSTS 为实际域名（多个用逗号分隔）并重启服务")

    debug_on = env_values.get("DJANGO_DEBUG", "").lower() == "true"
    redis_url = env_values.get("REDIS_URL", "")
    local_cache = env_values.get("ALLOW_LOCAL_SECURITY_CACHE", "").lower() == "true"
    if debug_on:
        log.warn("DJANGO_DEBUG 为 True，生产环境必须设为 False")
        add("生产环境请将 .env 中的 DJANGO_DEBUG 设为 False")
    if not redis_url and not local_cache:
        log.warn("未配置 REDIS_URL 且 ALLOW_LOCAL_SECURITY_CACHE=False，管理后台登录和 Token 校验会失败（返回 503）")
        add("修复 .env：配置 REDIS_URL（如 redis://127.0.0.1:6379/0）并将 ALLOW_LOCAL_SECURITY_CACHE=False；或单进程 runserver 场景将 ALLOW_LOCAL_SECURITY_CACHE=True，然后重新执行安装脚本重启服务")

    superadmins = env_values.get("SUPERADMIN_ACCOUNTS", "")
    admin_password = env_values.get("ADMIN_INIT_PASSWORD", "")
    if not admin_password or admin_password in ("admin123", "admin123456"):
        log.warn("ADMIN_INIT_PASSWORD 为空或仍是弱默认值，请修改为强密码")
        add("修改 .env 中的 ADMIN_INIT_PASSWORD 为强密码")
    if not superadmins or "admin123" in superadmins or "YourStrongPassword" in superadmins:
        log.warn("SUPERADMIN_ACCOUNTS 仍是默认/占位配置，请修改为真实的强密码")
        add("修改 .env 中的 SUPERADMIN_ACCOUNTS 为真实超管账号与强密码（JSON 数组）")


def step_prepare_env(ctx):
    args = ctx["args"]
    state = load_state()
    for sub in ("logs", "static", "media"):
        (APP_DIR / sub).mkdir(parents=True, exist_ok=True)

    env_created = False
    if ENV_FILE.exists() and not args.force_env:
        env_values = read_env(ENV_FILE)
        log.ok(".env 已存在，沿用现有配置")
        if not IS_WINDOWS:
            try:
                os.chmod(str(ENV_FILE), 0o600)
            except OSError:
                pass
        if args.host:
            log.warn("已有 .env，忽略 --host 参数；如需修改域名请直接编辑 .env 中的 ALLOWED_HOSTS")
        collect_manual_actions_from_env(env_values, ctx["manual_actions"])
        ctx["admin_password"] = env_values.get("ADMIN_INIT_PASSWORD", "")
        ctx["db_type"] = "mysql" if env_values.get("DB_ENGINE", "").startswith("django.db.backends.mysql") else "sqlite"
        ctx["env_created"] = False
        return "沿用已有 .env 配置"

    previous_env = {}
    if ENV_FILE.exists():
        previous_env = read_env(ENV_FILE)
        backup = ENV_FILE.with_name(".env.bak." + datetime.datetime.now().strftime("%Y%m%d%H%M%S"))
        shutil.copy2(str(ENV_FILE), str(backup))
        if not IS_WINDOWS:
            try:
                os.chmod(str(backup), 0o600)
            except OSError:
                pass
        log.warn("已备份原 .env 到 {}".format(backup))

    if not ENV_EXAMPLE.exists():
        raise InstallError("缺少 .env.example，无法生成配置文件")
    shutil.copy2(str(ENV_EXAMPLE), str(ENV_FILE))
    env_created = True

    db_type = "mysql" if args.db_mysql else ("sqlite" if args.db_sqlite else "")
    preserved_old_db = False
    old_engine = previous_env.get("DB_ENGINE", "")
    if not db_type and old_engine:
        if old_engine.startswith("django.db.backends.mysql"):
            db_type = "mysql"
            preserved_old_db = True
            log.info("未指定 --db-mysql/--db-sqlite，沿用原 .env 的 MySQL 数据库配置")
        elif old_engine.endswith("sqlite3") or old_engine == "sqlite":
            db_type = "sqlite"
            preserved_old_db = True
            log.info("未指定 --db-mysql/--db-sqlite，沿用原 .env 的 SQLite 配置")
    if not db_type:
        if sys.stdin.isatty():
            log.info("数据库类型: 1) MySQL（生产推荐） 2) SQLite（仅测试）")
            choice = prompt_value("请输入 1 或 2", "2")
            db_type = "mysql" if choice == "1" else "sqlite"
        else:
            db_type = "sqlite"

    admin_password = generate_password()
    set_env(ENV_FILE, "DJANGO_SECRET_KEY", secrets.token_urlsafe(50))
    set_env(ENV_FILE, "JWT_SECRET_KEY", secrets.token_urlsafe(50))
    if previous_env.get("FIELD_ENCRYPTION_KEY"):
        # 更换该密钥会导致历史加密的 AppSecret/企微 Secret 全部无法解密，重建配置时必须沿用
        set_env(ENV_FILE, "FIELD_ENCRYPTION_KEY", previous_env["FIELD_ENCRYPTION_KEY"])
        log.info("沿用原 .env 的 FIELD_ENCRYPTION_KEY，避免已有加密配置无法解密")
    else:
        set_env(ENV_FILE, "FIELD_ENCRYPTION_KEY", secrets.token_hex(32))
    # 未配置 REDIS_URL 时使用本地缓存，避免默认生成的新站点登录/Token 校验直接失败；
    # 多进程部署请配置 REDIS_URL 并将该项设为 False。
    set_env(ENV_FILE, "ALLOW_LOCAL_SECURITY_CACHE", "True")
    set_env(ENV_FILE, "DJANGO_DEBUG", "False")
    set_env(ENV_FILE, "MOCK_ENABLED", "False")
    allowed_hosts = args.host or "*"
    set_env(ENV_FILE, "ALLOWED_HOSTS", allowed_hosts)
    if not args.host:
        log.warn("未指定 --host，ALLOWED_HOSTS 设为 *（接受任意域名）；上线前请改为实际域名并重启服务")
    set_env(ENV_FILE, "ADMIN_INIT_PASSWORD", admin_password)
    set_env(
        ENV_FILE,
        "SUPERADMIN_ACCOUNTS",
        json.dumps([{"username": "admin", "password": admin_password}], ensure_ascii=False),
    )

    if previous_env.get("REDIS_URL"):
        set_env(ENV_FILE, "REDIS_URL", previous_env["REDIS_URL"])
        set_env(
            ENV_FILE,
            "ALLOW_LOCAL_SECURITY_CACHE",
            previous_env.get("ALLOW_LOCAL_SECURITY_CACHE", "False"),
        )
        log.info("沿用原 .env 的 Redis 与安全缓存配置")

    if db_type == "mysql":
        legacy_db = previous_env if preserved_old_db else {}
        db_name = args.db_name or legacy_db.get("DB_NAME", "") or prompt_value("数据库名", "unified_auth")
        db_user = args.db_user or legacy_db.get("DB_USER", "") or prompt_value("数据库用户名", "unified_auth")
        db_password = args.db_password or legacy_db.get("DB_PASSWORD", "")
        if not db_password:
            db_password = prompt_password("数据库密码")
        db_host = args.db_host or legacy_db.get("DB_HOST", "") or prompt_value("数据库地址", "127.0.0.1")
        db_port = args.db_port or legacy_db.get("DB_PORT", "") or prompt_value("数据库端口", "3306")
        if not db_password:
            raise InstallError("MySQL 模式必须提供数据库密码，请使用 --db-password \"你的密码\" 重新执行")
        set_env(ENV_FILE, "DB_ENGINE", "django.db.backends.mysql")
        set_env(ENV_FILE, "DB_NAME", db_name)
        set_env(ENV_FILE, "DB_USER", db_user)
        set_env(ENV_FILE, "DB_PASSWORD", db_password)
        set_env(ENV_FILE, "DB_HOST", db_host)
        set_env(ENV_FILE, "DB_PORT", db_port)
        log.ok("数据库配置: MySQL {}@{}:{}".format(db_name, db_host, db_port))
        if args.db_password:
            log.warn("数据库密码通过命令行传入，会留在命令历史中；部署后建议清理历史记录")
    else:
        set_env(ENV_FILE, "DB_ENGINE", "sqlite")
        set_env(ENV_FILE, "DB_NAME", "db.sqlite3")
        log.warn("使用 SQLite（db.sqlite3），生产环境建议改用 MySQL：重新执行并带 --db-mysql 参数")

    if not IS_WINDOWS:
        try:
            os.chmod(str(ENV_FILE), 0o600)
        except OSError:
            pass
    if LINITOM_MODE:
        try:
            _copy_file(ENV_FILE, SHARED_DIR / ".env")
            log.info("已把生成的 .env 保存到共享目录：{}".format(SHARED_DIR / ".env"))
        except OSError as exc:
            raise InstallError("保存 .env 到共享目录失败：{}".format(exc))
        sync_sqlite_with_shared()
    ctx["admin_password"] = admin_password
    ctx["db_type"] = db_type
    ctx["env_created"] = True
    log.ok("已生成 .env（密钥与管理员密码已随机生成）")
    collect_manual_actions_from_env(read_env(ENV_FILE), ctx["manual_actions"])
    state["env_initialized"] = True
    save_state(state)
    return "已生成 .env（随机密钥与管理员密码）"


def cleanup_stale_migrations():
    """清理旧版本残留、当前部署包已不存在的迁移文件，避免迁移图出现多个叶子节点冲突。"""
    manifest_file = APP_DIR / "install_manifest.json"
    if not manifest_file.exists():
        return [], None
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        expected = {str(item).replace("\\", "/") for item in manifest.get("migrations", [])}
    except (OSError, ValueError):
        log.warn("安装清单解析失败，跳过残留迁移文件检查")
        return [], None
    if not expected:
        return [], None
    removed = []
    backup_dir = None
    apps_dir = APP_DIR / "apps"
    if not apps_dir.exists():
        return [], None
    for app_dir in sorted(apps_dir.iterdir()):
        migrations_dir = app_dir / "migrations"
        if not migrations_dir.is_dir():
            continue
        for file in sorted(migrations_dir.glob("*.py")):
            rel = file.relative_to(APP_DIR).as_posix()
            if rel in expected:
                continue
            # 仅清理标准数字前缀迁移文件，避免误删 __init__.py 或迁移目录辅助脚本
            if file.name == "__init__.py" or not re.match(r"^\d+_.*\.py$", file.name):
                continue
            if backup_dir is None:
                backup_dir = APP_DIR / "logs" / "stale_migrations_backup" / datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            try:
                backup_file = backup_dir / app_dir.name / file.name
                backup_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(file), str(backup_file))
                file.unlink()
                removed.append(rel)
            except OSError as exc:
                raise InstallError("无法清理旧版本残留的迁移文件 {}：{}".format(rel, exc))
            pycache_dir = migrations_dir / "__pycache__"
            if pycache_dir.is_dir():
                for pyc in pycache_dir.glob(file.stem + ".*.pyc"):
                    try:
                        pyc.unlink()
                    except OSError:
                        pass
    return removed, backup_dir


def step_migrate(ctx):
    if not (APP_DIR / "manage.py").exists():
        raise InstallError("缺少 manage.py，请确认代码已完整拷贝到 {}".format(APP_DIR))
    removed, backup_dir = cleanup_stale_migrations()
    if removed:
        log.warn("已清理旧版本残留的迁移文件：{}（原文件已备份到 {}）".format(", ".join(removed), backup_dir))
    log.info("正在同步数据库结构（仅应用尚未执行的迁移）...")
    try:
        run([str(ctx["python"]), "manage.py", "migrate", "--noinput"])
    except InstallError as exc:
        raise InstallError(
            "数据库迁移失败：{}。请检查上方日志及 .env 中的数据库配置（MySQL 需先创建数据库且字符集为 utf8mb4）".format(exc)
        )
    log.ok("数据库结构已同步")
    return "数据库结构已同步（仅执行未应用的迁移）"


def step_init_data(ctx):
    log.info("正在初始化预置租户、权限、角色与管理员账户（已存在的数据不会重复创建）...")
    try:
        run([str(ctx["python"]), "manage.py", "init_data"])
    except InstallError:
        raise InstallError("init_data 执行失败，请查看上方报错")
    log.ok("预置数据已就绪（幂等，已有账户密码不会被重置）")
    return "预置数据已就绪（幂等）"


def step_collectstatic(ctx):
    log.info("正在收集静态文件...")
    try:
        run([str(ctx["python"]), "manage.py", "collectstatic", "--noinput"])
    except InstallError:
        raise InstallError("collectstatic 执行失败")
    log.ok("静态文件已收集到 {}".format(APP_DIR / "static"))
    return "静态文件已收集到 {}".format(APP_DIR / "static")


def port_in_use(port):
    import socket
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.5):
            return True
    except OSError:
        return False


def service_http_ok(port, attempts=8):
    import time
    import urllib.error
    import urllib.request

    url = "http://127.0.0.1:{}/admin-panel/login/".format(port)
    for _ in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    return True
        except urllib.error.HTTPError:
            pass
        except Exception:
            pass
        time.sleep(1)
    return False


def server_pid_file():
    return APP_DIR / "logs" / "server.pid"


def server_log_file():
    return APP_DIR / "logs" / "server.log"


def log_recent_error_log():
    for log_path in (server_log_file(), APP_DIR / "logs" / "error.log"):
        if not log_path.exists():
            continue
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]
        except OSError:
            continue
        if lines:
            log.warn("最近的服务日志（{}）：".format(log_path))
            for line in lines:
                log.info(line)
        return


def pid_alive(pid):
    if pid <= 0:
        return False
    if IS_WINDOWS:
        try:
            proc = subprocess.run(
                ["tasklist", "/FI", "PID eq {}".format(pid), "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=10,
            )
            return str(pid) in (proc.stdout or "")
        except (OSError, subprocess.SubprocessError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def find_listening_pids(port):
    pids = []
    if IS_WINDOWS:
        ps_command = (
            "Get-NetTCPConnection -State Listen -LocalPort {} -ErrorAction SilentlyContinue | "
            "Select-Object -ExpandProperty OwningProcess"
        ).format(port)
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_command],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=10,
            )
            for token in (proc.stdout or "").split():
                if token.isdigit():
                    pids.append(int(token))
        except (OSError, subprocess.SubprocessError):
            pass
        if not pids:
            try:
                proc = subprocess.run(
                    ["netstat", "-ano", "-p", "tcp"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="ignore",
                    timeout=10,
                )
                for line in (proc.stdout or "").splitlines():
                    parts = line.split()
                    if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[1].endswith(":{}".format(port)):
                        if parts[2] in ("0.0.0.0:0", "[::]:0") and parts[-1].isdigit():
                            pids.append(int(parts[-1]))
            except (OSError, subprocess.SubprocessError):
                pass
    else:
        if shutil.which("lsof"):
            try:
                proc = subprocess.run(
                    ["lsof", "-tiTCP:{}".format(port), "-sTCP:LISTEN"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="ignore",
                    timeout=10,
                )
                for token in (proc.stdout or "").split():
                    if token.isdigit():
                        pids.append(int(token))
            except (OSError, subprocess.SubprocessError):
                pass
        if not pids and shutil.which("ss"):
            try:
                proc = subprocess.run(
                    ["ss", "-ltnp"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="ignore",
                    timeout=10,
                )
                import re
                for line in (proc.stdout or "").splitlines():
                    if ":{} ".format(port) in line or line.rstrip().endswith(":{}".format(port)):
                        for match in re.findall(r"pid=(\d+)", line):
                            pids.append(int(match))
            except (OSError, subprocess.SubprocessError):
                pass
    result = []
    current_pid = os.getpid()
    for pid in pids:
        if pid != current_pid and pid not in result:
            result.append(pid)
    return result


def process_details(pid):
    """获取进程名称、可执行路径与命令行，用于重启前确认进程归属。"""
    if pid <= 0:
        return {}
    if IS_WINDOWS:
        ps_command = (
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
            "$p = Get-CimInstance Win32_Process -Filter \"ProcessId = {}\"; "
            "if ($p) {{ $p | Select-Object Name,ExecutablePath,CommandLine | ConvertTo-Json -Compress }}"
        ).format(int(pid))
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_command],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            text = (proc.stdout or "").strip()
            if not text or text == "null":
                return {}
            data = json.loads(text)
            return data if isinstance(data, dict) else {}
        except (OSError, subprocess.SubprocessError, ValueError):
            return {}
    try:
        raw = Path("/proc/{}/cmdline".format(int(pid))).read_bytes()
        cmdline = " ".join(part.decode("utf-8", "replace") for part in raw.split(b"\0") if part)
    except OSError:
        cmdline = ""
    exe = ""
    try:
        exe = os.readlink("/proc/{}/exe".format(int(pid)))
    except OSError:
        if cmdline:
            exe = cmdline.split()[0]
    name = Path(exe).name if exe else ""
    return {"Name": name, "ExecutablePath": exe, "CommandLine": cmdline}


def process_command_line(pid):
    return (process_details(pid).get("CommandLine") or "").strip()


def is_project_service_pid(pid, port=None):
    details = process_details(pid)
    cmdline = (details.get("CommandLine") or "").strip()
    exe = (details.get("ExecutablePath") or "").strip()
    name = (details.get("Name") or "").strip().lower()
    combined = "{} {}".format(cmdline, exe).replace("\\", "/").lower()
    is_python = name.startswith("python")
    has_runserver = "manage.py" in combined and "runserver" in combined
    app_marker = str(APP_DIR).replace("\\", "/").lower().rstrip("/")
    if has_runserver:
        if (app_marker and app_marker in combined) or ".venv/" in combined:
            return True
        # 宝塔等面板可能用相对路径或其它 Python 启动，监听指定端口的 runserver 视为本项目旧服务
        if port:
            return True
        return False
    if not (not cmdline and is_python):
        return False
    # 命令行不可用时，以监听端口返回本项目登录页作为兼容确认
    return bool(port and service_http_ok(port, attempts=1))


def stop_existing_server(port):
    pids = []
    listening_pids = find_listening_pids(port)
    pid_file = server_pid_file()
    if pid_file.exists():
        try:
            old_pid = int(pid_file.read_text(encoding="utf-8").strip())
            if pid_alive(old_pid):
                if is_project_service_pid(old_pid, port=port if old_pid in listening_pids else None):
                    pids.append(old_pid)
                else:
                    log.warn("PID 文件记录的进程 {} 已不是本项目服务，已忽略".format(old_pid))
        except (OSError, ValueError):
            pass
    foreign_pids = []
    for pid in listening_pids:
        if pid in pids:
            continue
        if is_project_service_pid(pid, port=port):
            pids.append(pid)
        else:
            foreign_pids.append(pid)
    if foreign_pids and service_http_ok(port, attempts=1):
        # 端口已返回本项目登录页，说明是宝塔等外部管理器包装启动的本项目服务，按兼容方式处理
        log.warn(
            "端口 {} 已被现有服务占用且返回本项目登录页，按宝塔自动启动占用兼容处理（PID：{}）".format(
                port, ", ".join(str(pid) for pid in foreign_pids)
            )
        )
        pids.extend(foreign_pids)
        foreign_pids = []
    if foreign_pids:
        for pid in foreign_pids:
            details = process_details(pid)
            if details:
                log.warn("未识别为项目服务的进程 PID {} 详情：{}".format(pid, json.dumps(details, ensure_ascii=False)))
        raise InstallError(
            "端口 {} 被非本项目进程占用（PID：{}），为避免误杀已中止；请先手动确认并停止该进程".format(
                port, ", ".join(str(pid) for pid in foreign_pids)
            )
        )
    if not pids:
        try:
            pid_file.unlink()
        except OSError:
            pass
        return "未发现运行中的旧服务进程"

    for pid in pids:
        if IS_WINDOWS:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="ignore",
                    timeout=15,
                )
            except (OSError, subprocess.SubprocessError):
                pass
        else:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass

    import time
    deadline = time.time() + 6
    while time.time() < deadline:
        if not port_in_use(port) and not any(pid_alive(pid) for pid in pids):
            break
        time.sleep(0.3)
    if not IS_WINDOWS:
        for pid in pids:
            if pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        time.sleep(0.3)
    if port_in_use(port):
        remaining = find_listening_pids(port)
        raise InstallError(
            "端口 {} 仍被占用（PID：{}），无法重启服务；请先手动停止旧进程".format(
                port, ", ".join(str(pid) for pid in remaining) or "未知"
            )
        )
    try:
        pid_file.unlink()
    except OSError:
        pass
    return "已停止旧服务进程（PID：{}）".format(", ".join(str(pid) for pid in pids))


def prepare_permissions(ctx):
    if IS_WINDOWS:
        return
    for sub in ("logs", "static", "media"):
        try:
            os.chmod(str(APP_DIR / sub), 0o755)
        except OSError:
            pass
    if os.geteuid() == 0:
        log.warn("当前以 root 身份运行，项目服务也将以 root 身份运行；Linux 生产环境建议使用普通用户执行 install.sh")
        actions = ctx.get("manual_actions")
        action = "Linux 生产环境建议改用普通用户执行 install.sh，或交由 systemd/进程管理器以专用用户运行服务"
        if actions is not None and action not in actions:
            actions.append(action)


def mark_external_restart(ctx, port):
    pids = find_listening_pids(port)
    pid = pids[0] if pids else None
    ctx["server_pid"] = pid
    if pid:
        try:
            server_pid_file().write_text(str(pid), encoding="utf-8")
        except OSError:
            pass
    ctx["service_status"] = "已由宝塔/外部服务管理器自动重启（端口 {}，PID {}）".format(port, pid or "未知")
    log.ok("检测到宝塔/外部服务管理器已自动重启并通过健康检查：http://127.0.0.1:{}（PID {}）".format(port, pid or "未知"))
    return ctx["service_status"]


def wait_external_restart(ctx, port, wait_seconds=None):
    """宝塔等外部进程管理器若在旧进程停止后自动拉起服务，则直接校验并视为重启完成。"""
    import time

    if wait_seconds is None:
        wait_seconds = float(getattr(ctx["args"], "restart_wait", 3.0))
    if wait_seconds <= 0:
        return False
    deadline = time.time() + wait_seconds
    while time.time() <= deadline:
        if port_in_use(port) and service_http_ok(port, attempts=5):
            mark_external_restart(ctx, port)
            return True
        time.sleep(0.3)
    return False


def rotate_server_log(log_file, max_bytes=10 * 1024 * 1024, keep=3):
    try:
        if not log_file.exists() or log_file.stat().st_size < max_bytes:
            return False
        for index in range(keep - 1, 0, -1):
            src = log_file.with_name(log_file.name + "." + str(index))
            dst = log_file.with_name(log_file.name + "." + str(index + 1))
            if src.exists():
                if dst.exists():
                    dst.unlink()
                src.rename(dst)
        target = log_file.with_name(log_file.name + ".1")
        if target.exists():
            target.unlink()
        log_file.rename(target)
        return True
    except OSError:
        return False


def start_runserver(ctx):
    port = str(ctx["args"].port)
    pid_file = server_pid_file()
    log_file = server_log_file()
    (APP_DIR / "logs").mkdir(parents=True, exist_ok=True)
    if rotate_server_log(log_file):
        log.info("服务日志已超过 10MB，已轮转备份到 {}".format(log_file.with_name(log_file.name + ".1")))
    cmd = [str(ctx["python"]), "manage.py", "runserver", "0.0.0.0:{}".format(port), "--noreload"]
    display_python = ".venv\\Scripts\\python.exe" if IS_WINDOWS else ".venv/bin/python"
    log.info(
        "启动命令（与宝塔配置一致）：{} manage.py runserver 0.0.0.0:{} --noreload".format(display_python, port)
    )
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    output = open(log_file, "ab")
    try:
        kwargs = {
            "cwd": str(APP_DIR),
            "stdin": subprocess.DEVNULL,
            "stdout": output,
            "stderr": subprocess.STDOUT,
            "env": env,
        }
        if IS_WINDOWS:
            kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **kwargs)
    except OSError as exc:
        raise InstallError("服务启动命令执行失败：{}".format(exc))
    finally:
        output.close()
    try:
        pid_file.write_text(str(proc.pid), encoding="utf-8")
    except OSError as exc:
        log.warn("写入服务 PID 文件失败：{}".format(exc))
    if not service_http_ok(port, attempts=20):
        if proc.poll() is not None:
            log.warn("服务进程已退出，退出码：{}".format(proc.returncode))
            # 宝塔等外部管理器可能在脚本启动后延迟拉起服务，二次确认避免误报失败
            if port_in_use(port) and service_http_ok(port, attempts=3):
                return mark_external_restart(ctx, port)
        log_recent_error_log()
        raise InstallError("服务启动失败或健康检查未通过，请查看 {}".format(log_file))
    if proc.poll() is not None:
        log_recent_error_log()
        raise InstallError("服务进程立即退出（退出码 {}），请查看 {}".format(proc.returncode, log_file))
    ctx["server_pid"] = proc.pid
    ctx["service_status"] = "已重启（runserver 0.0.0.0:{}，PID {}）".format(port, proc.pid)
    log.ok("服务已启动并通过健康检查：http://127.0.0.1:{}（PID {}）".format(port, proc.pid))
    return ctx["service_status"]


def restart_via_command(ctx, port):
    command = (getattr(ctx["args"], "restart_command", "") or "").strip()
    log.info("执行宝塔项目重启命令：{}".format(command))
    try:
        proc = subprocess.Popen(
            command,
            shell=True,
            cwd=str(APP_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=dict(os.environ, PYTHONIOENCODING="utf-8"),
        )
    except OSError as exc:
        raise InstallError("无法执行宝塔项目重启命令：{}".format(exc))
    for line in proc.stdout:
        line = line.rstrip()
        if line:
            log.info(line)
    returncode = proc.wait()
    if returncode != 0:
        raise InstallError("宝塔项目重启命令执行失败（退出码 {}）：{}".format(returncode, command))
    if not service_http_ok(port, attempts=20):
        if wait_external_restart(ctx, port):
            return ctx["service_status"]
        log_recent_error_log()
        raise InstallError("宝塔项目重启命令已执行，但健康检查未通过，请查看 {}".format(server_log_file()))
    pids = find_listening_pids(port)
    ctx["server_pid"] = pids[0] if pids else None
    ctx["service_status"] = "已通过宝塔项目重启命令重启并通过健康检查（端口 {}，PID {}）".format(
        port, ctx["server_pid"] or "未知"
    )
    log.ok(ctx["service_status"])
    return ctx["service_status"]


def step_service(ctx):
    prepare_permissions(ctx)
    if LINITOM_MODE and not LINITOM_RESTART_IN_SCRIPT:
        log.info("检测到 LinITOM 托管运行：安装脚本只负责准备版本，不在此处启停服务")
        ctx["service_status"] = "已跳过（由 LinITOM 切换活路径后重启服务）"
        log.ok(ctx["service_status"])
        return ctx["service_status"]
    if ctx["args"].no_service:
        log.warn("已指定 --no-service，跳过服务启动/重启（请在宝塔面板中重启服务）")
        ctx["service_status"] = "已跳过（--no-service）"
        return ctx["service_status"]
    port = str(ctx["args"].port)
    if getattr(ctx["args"], "restart_command", ""):
        return restart_via_command(ctx, port)
    if port_in_use(port):
        log.info("端口 {} 已被旧服务占用，按宝塔自动启动兼容处理：停止旧进程后按宝塔配置命令重启...".format(port))
    log.info("正在停止旧服务（端口 {}）...".format(port))
    stop_detail = stop_existing_server(port)
    log.ok(stop_detail)
    if wait_external_restart(ctx, port):
        return ctx["service_status"]
    log.info("正在使用本地 .venv 按宝塔配置命令启动服务（端口 {}）...".format(port))
    return start_runserver(ctx)


def print_summary(ctx):
    args = ctx["args"]
    print("")
    print(_color("0;32", "=" * 60))
    print(_color("0;32", "  部署{}".format("完成" if ctx.get("success", True) else "失败")))
    print(_color("0;32", "=" * 60))
    print("部署模式 : {}".format("首次初始化" if ctx.get("is_initial") else "增量更新"))
    if LINITOM_MODE:
        print("运行方式 : LinITOM 版本目录模式")
        print("共享目录 : {}".format(SHARED_DIR))
    print("项目目录 : {}".format(APP_DIR))
    if ctx.get("venv_dir"):
        print("虚拟环境 : {}".format(ctx["venv_dir"]))
    print("配置文件 : {}".format(ENV_FILE))
    print("安装日志 : {}".format(LOG_FILE or "未生成"))
    if IS_WINDOWS:
        print("启动命令 : .venv\\Scripts\\python.exe manage.py runserver 0.0.0.0:{} --noreload（宝塔配置命令）".format(args.port))
    else:
        print("启动命令 : .venv/bin/python manage.py runserver 0.0.0.0:{} --noreload（宝塔配置命令）".format(args.port))
    if ctx.get("service_pid"):
        print("服务 PID : {}".format(ctx["server_pid"]))
    if ctx.get("service_status"):
        print("服务状态 : {}".format(ctx["service_status"]))
    print("服务日志 : {}".format(APP_DIR / "logs" / "server.log"))
    print("后台地址 : http://127.0.0.1:{}/admin-panel/".format(args.port))
    print("管理员   : admin")
    if ctx.get("env_created") and ctx.get("admin_password"):
        print("管理员密码: {}".format(ctx["admin_password"]))
        print("（该密码为本次生成，已写入 .env，仅本次展示）")
    elif ctx.get("admin_password"):
        print("管理员密码: 请查看 .env 中的 ADMIN_INIT_PASSWORD")
    else:
        print("管理员密码: 请查看 .env 中的 ADMIN_INIT_PASSWORD")

    print("")
    print("步骤结果 :")
    for name, status, detail in ctx.get("results", []):
        mark = "[OK]" if status == "ok" else "[FAIL]"
        print("  {} {}：{}".format(mark, name, detail))

    actions = []
    for item in ctx.get("manual_actions", []):
        if item not in actions:
            actions.append(item)
    print("")
    print("需要管理员手动操作的事项：")
    if actions:
        for index, item in enumerate(actions, 1):
            print("  {}. {}".format(index, item))
    else:
        print("  无")
    print("")
    if LOG_FILE:
        print("详细日志已保存到：{}".format(LOG_FILE))
        print("")


def save_install_result(ctx):
    state = load_state()
    state["installed_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    state["last_platform"] = platform.system()
    save_state(state)


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    global LOG_FILE
    LOG_FILE = LOG_DIR / "install_{}.log".format(datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
    try:
        os.close(os.open(str(LOG_FILE), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600))
        if not IS_WINDOWS:
            os.chmod(str(LOG_FILE), 0o600)
    except OSError:
        pass
    log.path = LOG_FILE

    log._write(_color("0;36", "=========================================="))
    log._write(_color("0;36", "  统一账户认证服务 - 一键安装部署"))
    log._write(_color("0;36", "=========================================="))
    log._write("项目目录: {}".format(APP_DIR))
    log._write("安装日志: {}".format(LOG_FILE))
    log._write("执行时间: {}".format(datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")))

    try:
        prepare_shared_layout()
    except (InstallError, OSError) as exc:
        log.fail("准备共享目录失败：{}".format(exc))
        return 1

    ctx = {
        "args": args,
        "manual_actions": [],
        "results": [],
        "is_initial": not (ENV_FILE.exists() or bool(load_state().get("installed_at"))),
        "env_created": False,
        "success": True,
        "service_status": "",
        "admin_password": "",
        "venv_dir": None,
        "python": None,
        "db_type": "",
        "server_pid": None,
    }

    steps = [
        ("检查 Python 环境", step_check_python, "环境检查通过"),
        ("准备本地虚拟环境 .venv", step_prepare_venv, "本地虚拟环境 .venv 就绪"),
        ("安装依赖到 .venv", step_install_deps, "依赖校验完成"),
        ("生成/检查配置文件 .env", step_prepare_env, "配置文件就绪（已有 .env 不会被覆盖）"),
        ("数据库迁移", step_migrate, "数据库结构已同步（仅执行未应用的迁移）"),
        ("初始化基础数据", step_init_data, "预置数据已就绪（幂等）"),
        ("收集静态文件", step_collectstatic, "静态文件已刷新"),
        ("重启项目服务", step_service, "服务重启步骤完成"),
    ]

    total = len(steps)
    for index, (name, func, detail) in enumerate(steps, 1):
        log.title("[{}/{}] {}".format(index, total, name))
        try:
            result_detail = func(ctx) or detail
            log.ok("步骤结果：{}".format(result_detail))
            ctx["results"].append((name, "ok", result_detail))
        except InstallError as exc:
            log.fail(str(exc))
            ctx["success"] = False
            ctx["results"].append((name, "fail", str(exc)))
            break
        except KeyboardInterrupt:
            log.fail("用户中断部署")
            ctx["success"] = False
            ctx["results"].append((name, "fail", "用户中断"))
            break
        except Exception as exc:
            import traceback
            detail_err = "{}: {}".format(type(exc).__name__, exc)
            log.fail("未预期错误：" + detail_err)
            trace = traceback.format_exc()
            if LOG_FILE:
                try:
                    with open(LOG_FILE, "a", encoding="utf-8") as fh:
                        fh.write(trace + "\n")
                except OSError:
                    pass
            ctx["success"] = False
            ctx["results"].append((name, "fail", detail_err))
            break

    if ctx["success"]:
        save_install_result(ctx)
        ctx["manual_actions"].extend([
            "确认 Nginx 已反向代理到 http://127.0.0.1:{}（IPv4 127.0.0.1，不要带路径）".format(args.port),
            "确认域名解析、HTTPS 证书与 .env 中 ALLOWED_HOSTS 一致（修改 .env 后需重新执行安装脚本重启服务）",
            "首次登录管理后台后立即修改管理员密码",
            "升级前请先备份数据库与 .env（脚本不会自动备份数据库）",
        ])
        if LINITOM_MODE:
            if LINITOM_RESTART_IN_SCRIPT:
                ctx["manual_actions"].append("已按 UAIS_RESTART_IN_SCRIPT 在脚本内重启服务，请在 LinITOM 项目配置中把重启方式设为 script 并配置健康检查")
            else:
                ctx["manual_actions"].append(
                    "LinITOM 模式下安装脚本只准备版本、不重启服务：请在维护中心项目配置中设置重启方式（service 需填写真实服务名并确保服务指向 current；或 none 由外部管理器负责）"
                )
        elif args.no_service:
            ctx["manual_actions"].append("当前使用 --no-service 跳过了服务重启，请立即在宝塔面板中重启项目服务使本次变更生效")
        else:
            ctx["manual_actions"].append(
                "当前服务按宝塔配置命令启动（.venv 虚拟环境 + runserver 0.0.0.0:{} --noreload），服务器重启后需重新执行安装脚本或在宝塔中启动服务".format(args.port)
            )
    else:
        ctx["manual_actions"].append(
            "请根据失败步骤提示和安装日志 {} 修复后，重新执行安装脚本".format(LOG_FILE or "logs/install_*.log")
        )

    print_summary(ctx)
    if ctx["success"] and LINITOM_MODE:
        sync_sqlite_back_to_shared()
        # LinITOM 以独立成行的 INSTALL_COMPLETE 判定安装脚本成功
        print("INSTALL_COMPLETE", flush=True)
        if LINITOM_RESTART_IN_SCRIPT and not args.no_service:
            print("SERVICE_RESTARTED", flush=True)
    if LOG_FILE and not IS_WINDOWS:
        try:
            os.chmod(str(LOG_FILE), 0o600)
        except OSError:
            pass
    return 0 if ctx["success"] else 1


if __name__ == "__main__":
    sys.exit(main())
