#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一账户认证服务 - 跨平台一键部署脚本（Windows / Linux）。

由 scripts/package.py 打包时生成到 dist/deploy.py，可重复执行（幂等）：
  首次部署：创建虚拟环境 -> 安装依赖 -> 生成 .env -> 数据库迁移
            -> 初始化基础数据 -> 收集静态文件 -> 启动/重启服务
  覆盖升级：复用虚拟环境并按 requirements.txt 变更更新依赖 -> 沿用 .env
            -> 应用新迁移 -> 补齐预置数据 -> 刷新静态文件 -> 重启服务

用法：
  python deploy.py
  python deploy.py --host auth.example.com --port 8001
  python deploy.py --db-mysql --db-name unified_auth --db-user unified_auth --db-password '密码'
  python deploy.py --skip-deps --no-service
  python deploy.py --help
"""
import argparse
import datetime
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import string
import subprocess
import sys
from pathlib import Path

IS_WINDOWS = os.name == "nt"
APP_DIR = Path(__file__).resolve().parent
ENV_FILE = APP_DIR / ".env"
ENV_EXAMPLE = APP_DIR / ".env.example"
REQUIREMENTS_FILE = APP_DIR / "requirements.txt"
STATE_FILE = APP_DIR / ".deploy_state.json"
LOG_DIR = APP_DIR / "logs"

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


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="统一账户认证服务 - 跨平台一键部署（Windows / Linux，可重复执行）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python deploy.py\n"
            "  python deploy.py --db-mysql --db-name unified_auth --db-user unified_auth --db-password '密码'\n"
            "  python deploy.py --host auth.example.com --port 8001\n"
            "  python deploy.py --skip-deps --no-service\n"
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
    parser.add_argument("--port", default="8001", help="Gunicorn 监听端口，默认 8001")
    parser.add_argument(
        "--venv",
        default=os.getenv("VENV_DIR", ""),
        help="指定虚拟环境目录（默认优先检测运行中服务使用的虚拟环境）",
    )
    parser.add_argument("--skip-deps", action="store_true", help="跳过依赖安装")
    parser.add_argument("--no-service", action="store_true", help="完成初始化后不启动/重启服务")
    parser.add_argument("--force-env", action="store_true", help="重新生成 .env（原文件自动备份）")
    return parser.parse_args(argv)


class DeployError(RuntimeError):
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
        raise DeployError(message)
    return CompletedResult(returncode, "\n".join(lines))


def venv_python(venv_dir):
    if IS_WINDOWS:
        return Path(venv_dir) / "Scripts" / "python.exe"
    return Path(venv_dir) / "bin" / "python"


def detect_runtime_venv():
    """优先识别当前实际运行 UAIS 的虚拟环境，避免把依赖装到另一个 venv。"""
    if IS_WINDOWS:
        ps_command = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.CommandLine -match 'manage\\.py\\s+runserver|gunicorn.*config\\.wsgi|waitress' } | "
            "Select-Object -First 1 -ExpandProperty ExecutablePath"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_command],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            output = proc.stdout or ""
        except (OSError, subprocess.SubprocessError):
            output = ""
        for raw in output.splitlines():
            exe = raw.strip().strip('"')
            if not exe:
                continue
            python_path = Path(exe)
            if python_path.name.lower() != "python.exe":
                continue
            if python_path.parent.name.lower() == "scripts":
                candidate = python_path.parent.parent
                if venv_python(candidate).exists():
                    return candidate
        return None
    try:
        proc = subprocess.run(
            ["ps", "-eo", "args="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        output = proc.stdout or ""
    except (OSError, subprocess.SubprocessError):
        output = ""
    for raw in output.splitlines():
        line = raw.strip()
        if "gunicorn" not in line or "config.wsgi:application" not in line:
            continue
        parts = line.split()
        if not parts:
            continue
        exe = parts[0]
        if exe.endswith("/bin/gunicorn"):
            candidate = Path(exe).parent.parent
            if venv_python(candidate).exists():
                return candidate

    service_file = Path("/etc/systemd/system/unified_auth.service")
    if service_file.exists():
        try:
            for raw in service_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if not raw.startswith("ExecStart="):
                    continue
                value = raw.split("=", 1)[1].strip()
                parts = value.split()
                if parts and parts[0].endswith("/bin/gunicorn"):
                    candidate = Path(parts[0]).parent.parent
                    if venv_python(candidate).exists():
                        return candidate
                break
        except OSError:
            pass
    return None


def find_existing_venvs():
    """返回项目中已存在的虚拟环境，优先使用 .venv。"""
    candidates = []
    for path in (
        APP_DIR / ".venv",
        APP_DIR / "venv",
        APP_DIR.parent / ".venv",
        APP_DIR.parent / "venv",
    ):
        if not venv_python(path).exists():
            continue
        resolved = path.resolve()
        if resolved not in candidates:
            candidates.append(resolved)
    return candidates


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


def step_check_python(ctx):
    if sys.version_info < (3, 8):
        raise DeployError("需要 Python 3.8+，当前版本 {}，请先升级 Python".format(platform.python_version()))
    ctx["python_ok"] = True
    log.ok("Python {}（{}）".format(platform.python_version(), sys.executable))
    log.info("操作系统: {} {}".format(platform.system(), platform.release()))
    log.info("项目目录: {}".format(APP_DIR))


def step_prepare_venv(ctx):
    venv_dir = None
    targets = []
    requested = (getattr(ctx["args"], "venv", "") or "").strip()
    if requested:
        venv_dir = Path(requested).expanduser()
        if not venv_python(venv_dir).exists():
            raise DeployError("指定的虚拟环境不可用：{}".format(venv_dir))
        log.info("使用指定虚拟环境：{}".format(venv_dir))
        targets = [venv_dir]
    else:
        runtime_venv = detect_runtime_venv()
        if runtime_venv is not None:
            venv_dir = runtime_venv
            targets = [venv_dir]
            log.info("检测到运行中服务使用的虚拟环境：{}".format(venv_dir))
        else:
            existing = find_existing_venvs()
            if existing:
                venv_dir = existing[0]
                targets = existing
                if len(existing) > 1:
                    log.warn(
                        "检测到多个虚拟环境：{}，将优先使用 {} 并逐一校验/安装全部环境的依赖".format(
                            ", ".join(str(item) for item in existing), venv_dir
                        )
                    )
    if venv_dir is None:
        venv_dir = APP_DIR / "venv"
        log.info("未发现虚拟环境，正在创建：{}".format(venv_dir))
        try:
            run([sys.executable, "-m", "venv", str(venv_dir)])
        except DeployError as exc:
            raise DeployError(
                "虚拟环境创建失败：{}。Linux 请先安装 venv 模块（Ubuntu: apt install -y python3-venv）".format(exc)
            )
        targets = [venv_dir]
    py = venv_python(venv_dir)
    if not py.exists():
        raise DeployError("虚拟环境不可用：{}".format(venv_dir))
    proc = run([str(py), "--version"], capture=True, check=False)
    if proc.returncode != 0:
        raise DeployError("虚拟环境 Python 无法执行：{}".format(py))
    ctx["venv_dir"] = venv_dir
    ctx["venv_candidates"] = targets
    ctx["python"] = py
    log.ok("虚拟环境：{}（{}）".format(venv_dir, (proc.stdout or "").strip()))


def step_install_deps(ctx):
    targets = ctx.get("venv_candidates") or [ctx["venv_dir"]]
    state = load_state()
    req_hash = sha256_of(REQUIREMENTS_FILE)
    deps_changed = False

    for target in targets:
        py = venv_python(target)
        django_ok = run([str(py), "-c", "import django"], capture=True, check=False).returncode == 0
        missing = missing_requirements(py)
        deps_ok = django_ok and not missing

        if ctx["args"].skip_deps:
            if deps_ok:
                log.warn("已指定 --skip-deps，跳过依赖安装：{}".format(target))
            else:
                log.warn(
                    "已指定 --skip-deps，但虚拟环境 {} 缺少依赖：{}".format(
                        target, ", ".join(missing) or "django"
                    )
                )
            continue

        if deps_ok and req_hash and state.get("requirements_sha256") == req_hash:
            if len(targets) == 1:
                log.ok("requirements.txt 未变化，依赖已就绪，跳过安装")
            else:
                log.ok("虚拟环境 {} 依赖已就绪，跳过安装".format(target))
            continue

        if not deps_ok and req_hash and state.get("requirements_sha256") == req_hash:
            log.warn(
                "requirements.txt 未变化，但虚拟环境 {} 缺少依赖：{}，重新安装".format(
                    target, ", ".join(missing) or "django"
                )
            )

        log.info("正在为虚拟环境 {} 安装 Python 依赖（首次安装或依赖有更新，请耐心等待）...".format(target))
        run([str(py), "-m", "pip", "install", "--upgrade", "pip"], capture=True, check=False)
        try:
            run([str(py), "-m", "pip", "install", "-r", str(REQUIREMENTS_FILE)], capture=True)
        except DeployError:
            log.warn("依赖安装失败，尝试先单独安装 cryptography 后重试")
            run([str(py), "-m", "pip", "install", "--upgrade", "pip"], capture=True, check=False)
            try:
                run([str(py), "-m", "pip", "install", "cryptography==42.0.5"], capture=True)
                run([str(py), "-m", "pip", "install", "-r", str(REQUIREMENTS_FILE)], capture=True)
            except DeployError:
                raise DeployError(
                    "依赖安装失败，请检查服务器网络或更换 pip 源；Linux 若编译失败请安装 python3-dev build-essential"
                )
        missing = missing_requirements(py)
        if missing:
            raise DeployError(
                "依赖安装后仍缺少：{}。请检查 pip 源或虚拟环境 {}".format(", ".join(missing), target)
            )
        deps_changed = True

    if ctx["args"].skip_deps:
        ctx["deps_changed"] = False
        return

    if deps_changed:
        state["requirements_sha256"] = req_hash
        save_state(state)
        log.ok("依赖安装完成并通过校验")
    ctx["deps_changed"] = deps_changed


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
        log.warn("未配置 REDIS_URL 且 ALLOW_LOCAL_SECURITY_CACHE=False，安全缓存相关接口会返回 503")
        add("配置 .env 中的 REDIS_URL（如 redis://127.0.0.1:6379/0）或确认本地缓存策略后重启服务")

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
        if args.host:
            log.warn("已有 .env，忽略 --host 参数；如需修改域名请直接编辑 .env 中的 ALLOWED_HOSTS")
        collect_manual_actions_from_env(env_values, ctx["manual_actions"])
        ctx["admin_password"] = env_values.get("ADMIN_INIT_PASSWORD", "")
        ctx["db_type"] = "mysql" if env_values.get("DB_ENGINE", "").startswith("django.db.backends.mysql") else "sqlite"
        ctx["env_created"] = False
        return

    if ENV_FILE.exists():
        backup = ENV_FILE.with_name(".env.bak." + datetime.datetime.now().strftime("%Y%m%d%H%M%S"))
        shutil.copy2(str(ENV_FILE), str(backup))
        log.warn("已备份原 .env 到 {}".format(backup))

    if not ENV_EXAMPLE.exists():
        raise DeployError("缺少 .env.example，无法生成配置文件")
    shutil.copy2(str(ENV_EXAMPLE), str(ENV_FILE))
    env_created = True

    db_type = "mysql" if args.db_mysql else ("sqlite" if args.db_sqlite else "")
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
    set_env(ENV_FILE, "FIELD_ENCRYPTION_KEY", secrets.token_hex(32))
    set_env(ENV_FILE, "ALLOW_LOCAL_SECURITY_CACHE", "False")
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

    if db_type == "mysql":
        db_name = args.db_name or prompt_value("数据库名", "unified_auth")
        db_user = args.db_user or prompt_value("数据库用户名", "unified_auth")
        db_password = args.db_password or prompt_password("数据库密码")
        db_host = args.db_host or prompt_value("数据库地址", "127.0.0.1")
        db_port = args.db_port or prompt_value("数据库端口", "3306")
        if not db_password:
            raise DeployError("MySQL 模式必须提供数据库密码，请使用 --db-password '你的密码' 重新执行")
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
    ctx["admin_password"] = admin_password
    ctx["db_type"] = db_type
    ctx["env_created"] = True
    log.ok("已生成 .env（密钥与管理员密码已随机生成）")
    collect_manual_actions_from_env(read_env(ENV_FILE), ctx["manual_actions"])
    state["env_initialized"] = True
    save_state(state)


def cleanup_stale_migrations():
    """清理旧版本残留、当前部署包已不存在的迁移文件，避免迁移图出现多个叶子节点冲突。"""
    manifest_file = APP_DIR / "deploy_manifest.json"
    if not manifest_file.exists():
        return []
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        expected = {str(item).replace("\\", "/") for item in manifest.get("migrations", [])}
    except (OSError, ValueError):
        log.warn("部署清单解析失败，跳过残留迁移文件检查")
        return []
    if not expected:
        return []
    removed = []
    apps_dir = APP_DIR / "apps"
    if not apps_dir.exists():
        return []
    for app_dir in sorted(apps_dir.iterdir()):
        migrations_dir = app_dir / "migrations"
        if not migrations_dir.is_dir():
            continue
        for file in sorted(migrations_dir.glob("*.py")):
            rel = file.relative_to(APP_DIR).as_posix()
            if rel in expected:
                continue
            try:
                file.unlink()
                removed.append(rel)
            except OSError as exc:
                raise DeployError("无法清理旧版本残留的迁移文件 {}：{}".format(rel, exc))
            pycache_dir = migrations_dir / "__pycache__"
            if pycache_dir.is_dir():
                for pyc in pycache_dir.glob(file.stem + ".*.pyc"):
                    try:
                        pyc.unlink()
                    except OSError:
                        pass
    return removed


def step_migrate(ctx):
    if not (APP_DIR / "manage.py").exists():
        raise DeployError("缺少 manage.py，请确认代码已完整拷贝到 {}".format(APP_DIR))
    removed = cleanup_stale_migrations()
    if removed:
        log.warn("已清理旧版本残留的迁移文件：{}".format(", ".join(removed)))
    log.info("正在同步数据库结构（仅应用尚未执行的迁移）...")
    try:
        run([str(ctx["python"]), "manage.py", "migrate", "--noinput"])
    except DeployError as exc:
        raise DeployError(
            "数据库迁移失败：{}。请检查上方日志及 .env 中的数据库配置（MySQL 需先创建数据库且字符集为 utf8mb4）".format(exc)
        )
    log.ok("数据库结构已同步")


def step_init_data(ctx):
    log.info("正在初始化预置租户、权限、角色与管理员账户（已存在的数据不会重复创建）...")
    try:
        run([str(ctx["python"]), "manage.py", "init_data"])
    except DeployError:
        raise DeployError("init_data 执行失败，请查看上方报错")
    log.ok("预置数据已就绪（幂等，已有账户密码不会被重置）")


def step_collectstatic(ctx):
    log.info("正在收集静态文件...")
    try:
        run([str(ctx["python"]), "manage.py", "collectstatic", "--noinput"])
    except DeployError:
        raise DeployError("collectstatic 执行失败")
    log.ok("静态文件已收集到 {}".format(APP_DIR / "static"))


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
                if response.status < 500:
                    return True
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                return True
        except Exception:
            pass
        time.sleep(1)
    return False


def log_recent_error_log():
    error_log = APP_DIR / "logs" / "error.log"
    if not error_log.exists():
        return
    try:
        lines = error_log.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]
    except OSError:
        return
    if lines:
        log.warn("最近的服务错误日志（{}）：".format(error_log))
        for line in lines:
            log.info(line)


def prepare_permissions(ctx):
    if IS_WINDOWS:
        return
    for sub in ("logs", "static", "media"):
        try:
            os.chmod(str(APP_DIR / sub), 0o755)
        except OSError:
            pass
    if os.geteuid() != 0:
        return
    run_user = ""
    for candidate in ("www", "www-data"):
        if shutil.which("id") and run(["/usr/bin/id", candidate], capture=True, check=False).returncode == 0:
            run_user = candidate
            break
    if not run_user:
        return
    for sub in ("logs", "static", "media"):
        run(["/bin/chown", "-R", "{}:{}".format(run_user, run_user), str(APP_DIR / sub)], capture=True, check=False)
    if ENV_FILE.exists():
        run(["/bin/chown", "{}:{}".format(run_user, run_user), str(ENV_FILE)], capture=True, check=False)
    sqlite_file = APP_DIR / "db.sqlite3"
    if sqlite_file.exists():
        run(["/bin/chown", "{}:{}".format(run_user, run_user), str(sqlite_file)], capture=True, check=False)
    ctx["run_user"] = run_user
    log.ok("目录属主设置为 {}".format(run_user))


def restart_service_linux(ctx):
    port = ctx["args"].port
    gunicorn = ctx["venv_dir"] / "bin" / "gunicorn"
    if not gunicorn.exists():
        raise DeployError("未找到 gunicorn（{}），请检查虚拟环境 {} 的依赖安装".format(gunicorn, ctx["venv_dir"]))

    sup = run(["supervisorctl", "status", "unified_auth"], capture=True, check=False) if shutil.which("supervisorctl") else None
    if sup is not None and any(word in (sup.stdout or "") for word in ("RUNNING", "STOPPED", "FATAL", "STARTING", "BACKOFF", "EXITED")):
        restarted = run(["supervisorctl", "restart", "unified_auth"], capture=True, check=False).returncode == 0
        if not restarted:
            log_recent_error_log()
            raise DeployError("Supervisor 重启失败，请检查 unified_auth 状态")
        import time
        time.sleep(2)
        if not service_http_ok(port):
            log_recent_error_log()
            raise DeployError(
                "Supervisor 已执行重启但服务健康检查失败（127.0.0.1:{} 无响应）".format(port)
            )
        log.ok("已通过 Supervisor 重启 unified_auth")
        ctx["service_status"] = "已重启（Supervisor）"
        return

    if shutil.which("systemctl") and os.geteuid() == 0:
        unit_active = run(
            ["systemctl", "is-active", "--quiet", "unified_auth"], capture=True, check=False
        ).returncode == 0
        if not unit_active and port_in_use(port):
            log.warn(
                "端口 {} 已被其他进程占用（可能由宝塔 Python 项目管理），本次跳过 systemd 启动/重启；依赖已安装到检测到的虚拟环境，请在面板重启服务使新代码生效".format(port)
            )
            ctx["service_status"] = "跳过（端口被占用）"
            ctx["manual_actions"].append(
                "端口 {} 已被占用：请在宝塔 Python 项目/Supervisor 面板重启服务，或改用 --port 指定其他端口".format(port)
            )
            return
        run_user = ctx.get("run_user") or "root"
        service_file = Path("/etc/systemd/system/unified_auth.service")
        content = (
            "[Unit]\n"
            "Description=Unified Auth Service\n"
            "After=network.target\n\n"
            "[Service]\n"
            "User={user}\n"
            "WorkingDirectory={workdir}\n"
            "ExecStart={gunicorn} config.wsgi:application --bind 127.0.0.1:{port} --workers 4 "
            "--access-logfile {logs}/access.log --error-logfile {logs}/error.log\n"
            "Restart=always\n"
            "RestartSec=5\n\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        ).format(user=run_user, workdir=APP_DIR, gunicorn=gunicorn, port=port, logs=APP_DIR / "logs")
        try:
            service_file.write_text(content, encoding="utf-8")
        except OSError as exc:
            log.warn("写入 systemd 服务文件失败：{}".format(exc))
        run(["systemctl", "daemon-reload"], capture=True, check=False)
        run(["systemctl", "enable", "unified_auth"], capture=True, check=False)
        if run(["systemctl", "restart", "unified_auth"], capture=True, check=False).returncode != 0:
            log_recent_error_log()
            raise DeployError("systemd 启动失败，请执行 journalctl -u unified_auth -n 50 查看原因")
        import time
        time.sleep(2)
        if not service_http_ok(port):
            log_recent_error_log()
            raise DeployError(
                "systemd 已启动 unified_auth 但服务健康检查失败（127.0.0.1:{} 无响应），请执行 journalctl -u unified_auth -n 50 查看原因".format(port)
            )
        log.ok("已通过 systemd 启动 unified_auth（127.0.0.1:{}）".format(port))
        ctx["service_status"] = "已重启（systemd）"
        return

    pid_file = APP_DIR / "logs" / "gunicorn.pid"
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            os.kill(pid, 15)
            import time
            time.sleep(1)
        except (OSError, ValueError):
            pass
    elif port_in_use(port):
        log.warn("端口 {} 已被其他进程占用（可能由宝塔 Python 项目管理），本次跳过启动；依赖已安装到检测到的虚拟环境，请在面板重启服务使新代码生效".format(port))
        ctx["service_status"] = "跳过（端口被占用）"
        ctx["manual_actions"].append("端口 {} 已被占用：请在宝塔 Python 项目/Supervisor 面板重启服务，或改用 --port 指定其他端口".format(port))
        return

    cmd = [
        str(gunicorn), "config.wsgi:application",
        "--bind", "127.0.0.1:{}".format(port),
        "--workers", "4",
        "--daemon",
        "--pid", str(pid_file),
        "--access-logfile", str(APP_DIR / "logs" / "access.log"),
        "--error-logfile", str(APP_DIR / "logs" / "error.log"),
    ]
    run(cmd, capture=True, check=False)
    import time
    time.sleep(2)
    running = False
    if pid_file.exists():
        try:
            os.kill(int(pid_file.read_text(encoding="utf-8").strip()), 0)
            running = True
        except (OSError, ValueError):
            running = False
    if running and service_http_ok(port):
        log.ok("已后台启动 gunicorn（127.0.0.1:{}，PID {}）".format(port, pid_file.read_text(encoding="utf-8").strip()))
        log.warn("当前为终端后台进程，服务器重启后不会自动恢复，请用 Supervisor 或 systemd 托管")
        ctx["service_status"] = "已启动（后台 gunicorn）"
        ctx["manual_actions"].append("当前 gunicorn 为后台进程，服务器重启后不会自动恢复，建议改用 Supervisor/systemd 托管")
    else:
        log_recent_error_log()
        raise DeployError("gunicorn 启动失败或健康检查未通过，请查看 {}".format(APP_DIR / "logs" / "error.log"))


def step_service(ctx):
    prepare_permissions(ctx)
    if ctx["args"].no_service:
        log.warn("已指定 --no-service，跳过服务启动/重启")
        ctx["service_status"] = "跳过（--no-service）"
        return
    if IS_WINDOWS:
        log.warn("Windows 下不自动管理服务进程，请在部署完成后按实际托管方式重启服务")
        ctx["service_status"] = "需手动重启（Windows）"
        ctx["manual_actions"].append(
            "Windows 下请按实际托管方式重启服务（如 NSSM/WinSW/计划任务）；开发验证可执行：venv\\Scripts\\python.exe manage.py runserver 127.0.0.1:{}".format(ctx["args"].port)
        )
        return
    restart_service_linux(ctx)


def print_summary(ctx):
    args = ctx["args"]
    print("")
    print(_color("0;32", "=" * 60))
    print(_color("0;32", "  部署{}".format("完成" if ctx.get("success", True) else "失败")))
    print(_color("0;32", "=" * 60))
    print("部署模式 : {}".format("首次初始化" if ctx.get("is_initial") else "增量更新"))
    print("项目目录 : {}".format(APP_DIR))
    if ctx.get("venv_dir"):
        print("虚拟环境 : {}".format(ctx["venv_dir"]))
    print("配置文件 : {}".format(ENV_FILE))
    print("部署日志 : {}".format(LOG_FILE or "未生成"))
    if ctx.get("service_status"):
        print("服务状态 : {}".format(ctx["service_status"]))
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


def save_deploy_result(ctx):
    state = load_state()
    state["deployed_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    state["last_platform"] = platform.system()
    save_state(state)


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    global LOG_FILE
    LOG_FILE = LOG_DIR / "deploy_{}.log".format(datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
    log.path = LOG_FILE

    log._write(_color("0;36", "=========================================="))
    log._write(_color("0;36", "  统一账户认证服务 - 跨平台一键部署"))
    log._write(_color("0;36", "=========================================="))
    log._write("项目目录: {}".format(APP_DIR))
    log._write("部署日志: {}".format(LOG_FILE))
    log._write("执行时间: {}".format(datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")))

    ctx = {
        "args": args,
        "manual_actions": [],
        "results": [],
        "is_initial": not (ENV_FILE.exists() or bool(load_state().get("deployed_at"))),
        "env_created": False,
        "success": True,
        "service_status": "",
        "admin_password": "",
        "venv_dir": None,
        "python": None,
        "db_type": "",
    }

    steps = [
        ("检查 Python 环境", step_check_python, "环境检查通过"),
        ("准备虚拟环境", step_prepare_venv, "虚拟环境就绪（复用或新建）"),
        ("安装依赖", step_install_deps, "依赖已就绪（如需更新已自动安装）"),
        ("生成/检查配置文件 .env", step_prepare_env, "配置文件就绪（已有 .env 不会被覆盖）"),
        ("数据库迁移", step_migrate, "数据库结构已同步（仅执行未应用的迁移）"),
        ("初始化基础数据", step_init_data, "预置数据已就绪（幂等）"),
        ("收集静态文件", step_collectstatic, "静态文件已刷新"),
        ("目录授权与服务启动", step_service, "服务步骤完成"),
    ]

    total = len(steps)
    for index, (name, func, detail) in enumerate(steps, 1):
        log.title("[{}/{}] {}".format(index, total, name))
        try:
            func(ctx)
            ctx["results"].append((name, "ok", detail))
        except DeployError as exc:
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
        save_deploy_result(ctx)
        ctx["manual_actions"].extend([
            "Nginx 反向代理到 http://127.0.0.1:{}（静态目录 {}）".format(args.port, APP_DIR / "static"),
            "配置域名与 HTTPS，并确认 .env 中的 ALLOWED_HOSTS 与实际域名一致（修改后需重启服务）",
            "首次登录后台后立即修改管理员密码",
            "升级前请先备份数据库与 .env（脚本不会自动备份数据库）",
        ])

    print_summary(ctx)
    if LOG_FILE and not IS_WINDOWS:
        try:
            os.chmod(str(LOG_FILE), 0o600)
        except OSError:
            pass
    return 0 if ctx["success"] else 1


if __name__ == "__main__":
    sys.exit(main())
