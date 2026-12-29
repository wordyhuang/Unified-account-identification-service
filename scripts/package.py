import os
import fnmatch
import json
import shutil
import zipfile
import datetime
import logging
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
CODE_DIR = BASE_DIR / "code" / "unified_auth"
DOC_DIR = BASE_DIR / "document"
DIST_DIR = BASE_DIR / "dist"
OUT_DIR = BASE_DIR / "output"
LOG_DIR = BASE_DIR / "log" / "package"
INSTALL_TEMPLATE = BASE_DIR / "scripts" / "install_template.py"

# 打包时只拷贝 AI 对接路由文档：开发路由主文档 + document/apis/ 下 6 份无版本号 API 清单（始终最新版）
# + 管理员后台操作手册（部署运维使用）；接入方统一以 document/apis/ 下 API 清单为准
# 不拷贝 document/ 下的其他设计文档（需求规格、实现计划、企业微信设计等仅留本地开发用）
ROUTE_DOCS = [
    DOC_DIR / "管理员后台操作手册_v1.1.md",
    DOC_DIR / "apis" / "API_01_AUTH.md",
    DOC_DIR / "apis" / "API_02_OPEN.md",
    DOC_DIR / "apis" / "API_03_ADMIN.md",
    DOC_DIR / "apis" / "API_04_SUPERADMIN.md",
    DOC_DIR / "apis" / "API_05_PUBLIC.md",
    DOC_DIR / "apis" / "API_06_WEWORK.md",
]

EXCLUDE_DIRS = [
    "__pycache__",
    ".git",
    ".trae",
    "node_modules",
    "tests",
    ".pytest_cache",
    ".tox",
    ".mypy_cache",
    ".ruff_cache",
    ".idea",
    ".vscode",
    ".venv",
    "venv",
    "env",
    "logs",
    "media",
    "htmlcov",
]

EXCLUDE_FILES = [
    ".gitignore",
    ".env",
    ".env.*",
    ".install_state.json",
    "install_manifest.json",
    "*.pyc",
    "*.pyo",
    "*.egg-info",
    "*.log",
    "*.pid",
    "*.sqlite",
    "*.sqlite3",
    ".coverage",
    ".DS_Store",
    "Thumbs.db",
    # 接口调试请求体与临时脚本（历史遗留，不得进入部署包）
    "admin_login*.json",
    "login_req*.json",
    "refresh_req.json",
    "token_req.json",
    "check_user.py",
    # 过时的初始化 SQL 与误命名的 SQLite 库
    "db_init.sql",
    "unified_auth",
]


def setup_logging(log_file_path):
    log_file_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[
            logging.FileHandler(log_file_path, encoding="utf-8"),
            logging.StreamHandler()
        ]
    )


def should_include_file(file_path):
    file_name = file_path.name
    if file_name == ".env.example":
        return True
    for pattern in EXCLUDE_FILES:
        if fnmatch.fnmatch(file_name, pattern):
            return False
    return True


def should_include_dir(dir_path):
    dir_name = dir_path.name
    for exclude in EXCLUDE_DIRS:
        if dir_name == exclude:
            return False
    return True


def collect_files(source_dir):
    files_to_package = []
    for root, dirs, files in os.walk(source_dir):
        dirs[:] = [d for d in dirs if should_include_dir(Path(root) / d)]
        for file in files:
            file_path = Path(root) / file
            if should_include_file(file_path):
                files_to_package.append(file_path)
    return files_to_package


def copy_to_dist(source_dir, dist_dir):
    files_copied = []
    for root, dirs, files in os.walk(source_dir):
        dirs[:] = [d for d in dirs if should_include_dir(Path(root) / d)]
        for file in files:
            source_file = Path(root) / file
            if not should_include_file(source_file):
                continue
            rel_path = source_file.relative_to(source_dir)
            dest_file = dist_dir / rel_path
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_file, dest_file)
            files_copied.append(rel_path)
            logging.info(f"Copied: {rel_path}")
    return files_copied


def create_zip(dist_dir, zip_path):
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(dist_dir):
            for file in files:
                file_path = Path(root) / file
                arcname = file_path.relative_to(dist_dir.parent)
                zf.write(file_path, arcname)
                logging.info(f"Added to zip: {arcname}")


def check_migrations(source_dir):
    migrations = []
    apps_dir = source_dir / "apps"
    if not apps_dir.exists():
        return migrations
    
    for app_dir in apps_dir.iterdir():
        if not app_dir.is_dir():
            continue
        migrations_dir = app_dir / "migrations"
        if not migrations_dir.exists():
            continue
        
        for file in migrations_dir.iterdir():
            if file.is_file() and file.name.startswith("00") and file.name.endswith(".py"):
                migrations.append({
                    "app": app_dir.name,
                    "migration": file.name
                })
    
    return migrations


def generate_install_scripts(dist_dir, today):
    """生成 Linux / Windows 两个安装维护入口及共享核心 install.py。"""
    if not INSTALL_TEMPLATE.exists():
        raise FileNotFoundError(f"安装脚本模板不存在: {INSTALL_TEMPLATE}")

    install_py = dist_dir / "install.py"
    content = INSTALL_TEMPLATE.read_text(encoding="utf-8")
    install_py.write_text(content, encoding="utf-8")
    logging.info(f"Generated install script: {install_py.relative_to(dist_dir)}")

    install_linux = dist_dir / "install.sh"
    linux_content = (
        "#!/usr/bin/env bash\n"
        "# 统一账户认证服务 - Linux 安装维护入口\n"
        "# 用法：bash install.sh [选项]（所有依赖安装和运行均使用项目根目录 .venv）\n"
        "set -e\n"
        "cd \"$(dirname \"$0\")\"\n"
        "PY_BIN=\"\"\n"
        "for candidate in python3 python; do\n"
        "    if command -v \"$candidate\" >/dev/null 2>&1 && \\\n"
        "        \"$candidate\" -c \"import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)\" >/dev/null 2>&1; then\n"
        "        PY_BIN=\"$candidate\"\n"
        "        break\n"
        "    fi\n"
        "done\n"
        "if [ -z \"$PY_BIN\" ]; then\n"
        "    echo \"[FAIL] 未找到 Python 3.8+，请先安装 Python 后重试\" >&2\n"
        "    exit 1\n"
        "fi\n"
        "VENV_PYTHON=\".venv/bin/python\"\n"
        "if [ ! -x \"$VENV_PYTHON\" ]; then\n"
        "    echo \"[准备] 未发现本地虚拟环境 .venv，正在创建...\"\n"
        "    \"$PY_BIN\" -m venv .venv || {\n"
        "        echo \"[FAIL] 创建本地虚拟环境 .venv 失败（Ubuntu 可先执行 apt install -y python3-venv）\" >&2\n"
        "        exit 1\n"
        "    }\n"
        "    echo \"[OK] 本地虚拟环境 .venv 创建完成\"\n"
        "fi\n"
        "echo \"[执行] 使用本地 .venv Python 执行安装维护：$VENV_PYTHON\"\n"
        "exec \"$VENV_PYTHON\" install.py \"$@\"\n"
    )
    with open(str(install_linux), "w", encoding="utf-8", newline="\n") as handle:
        handle.write(linux_content)
    logging.info(f"Generated install script: {install_linux.relative_to(dist_dir)}")

    install_windows_ps1 = dist_dir / "install.ps1"
    ps1_content = (
        "# 统一账户认证服务 - Windows 安装维护入口\n"
        "# 用法：.\\install.ps1 [选项]（所有依赖安装和运行均使用项目根目录 .venv）\n"
        "$ErrorActionPreference = 'Stop'\n"
        "Set-Location -LiteralPath $PSScriptRoot\n"
        "$venvPython = Join-Path $PSScriptRoot '.venv\\Scripts\\python.exe'\n"
        "if (-not (Test-Path -LiteralPath $venvPython)) {\n"
        "    Write-Host '[准备] 未发现本地虚拟环境 .venv，正在创建...'\n"
        "    $bootstrap = $null\n"
        "    $candidates = @(\n"
        "        @{ Name = 'py'; Args = @('-3') },\n"
        "        @{ Name = 'python'; Args = @() }\n"
        "    )\n"
        "    foreach ($item in $candidates) {\n"
        "        if (-not (Get-Command $item['Name'] -ErrorAction SilentlyContinue)) { continue }\n"
        "        $probeArgs = @()\n"
        "        $probeArgs += $item['Args']\n"
        "        $probeArgs += @('-c', 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)')\n"
        "        & $item['Name'] @probeArgs *> $null\n"
        "        if ($LASTEXITCODE -eq 0) { $bootstrap = $item; break }\n"
        "    }\n"
        "    if (-not $bootstrap) {\n"
        "        Write-Host '[FAIL] 未找到 Python 3.8+，请先安装 Python 3.8+ 并加入 PATH 后重试。'\n"
        "        exit 1\n"
        "    }\n"
        "    $createArgs = @()\n"
        "    $createArgs += $bootstrap['Args']\n"
        "    $createArgs += @('-m', 'venv', '.venv')\n"
        "    & $bootstrap['Name'] @createArgs\n"
        "    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $venvPython)) {\n"
        "        Write-Host '[FAIL] 创建本地虚拟环境 .venv 失败。'\n"
        "        exit 1\n"
        "    }\n"
        "    Write-Host '[OK] 本地虚拟环境 .venv 创建完成'\n"
        "}\n"
        "Write-Host \"[执行] 使用本地 .venv Python 执行安装维护：$venvPython\"\n"
        "& $venvPython (Join-Path $PSScriptRoot 'install.py') @args\n"
        "exit $LASTEXITCODE\n"
    )
    # Windows PowerShell 5.1 需 UTF-8 BOM 才能正确解析中文，否则会按系统代码页解码导致语法错误
    install_windows_ps1.write_text(ps1_content, encoding="utf-8-sig")
    logging.info(f"Generated install script: {install_windows_ps1.relative_to(dist_dir)}")

    install_windows_bat = dist_dir / "install.bat"
    bat_content = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "powershell.exe -NoProfile -ExecutionPolicy Bypass -File \"%~dp0install.ps1\" %*\r\n"
        "exit /b %errorlevel%\r\n"
    )
    with open(str(install_windows_bat), "w", encoding="utf-8", newline="") as handle:
        handle.write(bat_content)
    logging.info(f"Generated install script: {install_windows_bat.relative_to(dist_dir)}")

    return [install_py, install_linux, install_windows_ps1, install_windows_bat]


def generate_install_manifest(dist_dir):
    """生成安装清单，供 install.py 清理旧版本残留的迁移文件。"""
    migrations = []
    apps_dir = dist_dir / "apps"
    if apps_dir.exists():
        for app_dir in sorted(apps_dir.iterdir()):
            migrations_dir = app_dir / "migrations"
            if migrations_dir.is_dir():
                for file in sorted(migrations_dir.glob("*.py")):
                    migrations.append(file.relative_to(dist_dir).as_posix())
    manifest = {
        "generated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "migrations": migrations,
    }
    manifest_file = dist_dir / "install_manifest.json"
    manifest_file.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    logging.info(f"Generated install manifest: {manifest_file.relative_to(dist_dir)} ({len(migrations)} migrations)")
    return manifest_file


def generate_update_notes(dist_dir, migrations, today):
    notes = []
    notes.append("=" * 60)
    notes.append(f"更新说明 - {today}")
    notes.append("=" * 60)
    notes.append("")
    
    if migrations:
        notes.append("【数据库更新】")
        notes.append("检测到以下迁移文件，请根据需要执行数据库更新：")
        notes.append("")
        for migration in sorted(migrations, key=lambda x: (x["app"], x["migration"])):
            notes.append(f"  - {migration['app']}: {migration['migration']}")
        notes.append("")
        notes.append("执行数据库更新的命令：")
        notes.append("  cd dist")
        notes.append("  python manage.py migrate")
        notes.append("")
    else:
        notes.append("【数据库更新】")
        notes.append("未检测到新的数据库迁移文件")
        notes.append("")
    
    notes.append("【一键安装维护脚本】")
    notes.append("安装包提供 Linux / Windows 两个入口，均固定使用项目根目录 .venv，幂等可重复执行：")
    notes.append("  Linux   : bash install.sh")
    notes.append("  Windows : install.bat（或 powershell -ExecutionPolicy Bypass -File install.ps1）")
    notes.append("  共享核心: install.py（由上面脚本自动调用，无需手工执行）")
    notes.append("脚本依次完成：检查 Python -> 准备本地 .venv -> 安装/校验依赖")
    notes.append("  -> 生成或检查 .env -> 数据库迁移 -> 初始化基础数据")
    notes.append("  -> 收集静态文件 -> 停止旧服务并按宝塔配置命令重启服务（runserver 0.0.0.0:8010 --noreload）")
    notes.append("  -> 输出每一步结果、步骤汇总和需要管理员手动操作的事项。")
    notes.append("常用参数：--host 域名 --port 8010 --db-mysql --db-name 库名 --db-user 用户 --db-password 密码")
    notes.append("  --skip-deps --no-service --restart-wait 3 --restart-command \"宝塔项目重启命令\" --force-env（详见 .venv Python install.py --help）")
    notes.append("  端口 8010 被现有服务占用时按宝塔自动启动占用兼容处理：识别旧服务后停止并按宝塔配置命令重启，或通过 --restart-command 调用宝塔项目重启")
    notes.append("  --force-env 未显式指定 --db-mysql/--db-sqlite 时会保留原 .env 的数据库、Redis 与 FIELD_ENCRYPTION_KEY 配置")
    notes.append("")
    notes.append("【安装升级步骤】")
    notes.append("1. 备份现有数据库和配置文件（.env）")
    notes.append("2. 停止服务")
    notes.append("3. 替换文件（.env 不在包内，不会被覆盖）")
    notes.append("4. 执行一键安装维护脚本（自动完成迁移、初始化、静态文件与服务重启）")
    if migrations:
        notes.append("   或手动执行数据库迁移: python manage.py migrate")
    notes.append("5. 按脚本结束时的「需要管理员手动操作的事项」完成收尾并启动服务")
    notes.append("")
    notes.append("=" * 60)
    
    notes_content = "\n".join(notes)
    
    notes_file = dist_dir / "UPDATE_NOTES.txt"
    with open(notes_file, "w", encoding="utf-8") as f:
        f.write(notes_content)
    
    for line in notes:
        logging.info(line)
    
    return notes_file


def main():
    today = datetime.date.today().strftime("%Y-%m-%d")
    log_file_path = LOG_DIR / f"{today}.log"
    setup_logging(log_file_path)
    
    logging.info("=" * 60)
    logging.info(f"Packaging started at {datetime.datetime.now()}")
    logging.info("=" * 60)
    
    try:
        if DIST_DIR.exists():
            shutil.rmtree(DIST_DIR)
            logging.info(f"Removed existing dist directory: {DIST_DIR}")
        
        DIST_DIR.mkdir(parents=True, exist_ok=True)
        logging.info(f"Created dist directory: {DIST_DIR}")
        
        copied_files = copy_to_dist(CODE_DIR, DIST_DIR)
        logging.info(f"Total code files copied: {len(copied_files)}")

        # 仅打包路由文档（不拷贝 document/ 下其他设计文档），供部署后 AI 对接使用
        doc_files = []
        for doc_src in ROUTE_DOCS:
            if not doc_src.exists():
                logging.warning(f"Route doc not found, skipped: {doc_src}")
                continue
            rel_path = doc_src.relative_to(DOC_DIR)
            doc_dest = DIST_DIR / "document" / rel_path
            doc_dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(doc_src, doc_dest)
            doc_files.append(rel_path)
            logging.info(f"Copied route doc: document/{rel_path}")
        logging.info(f"Total route docs copied: {len(doc_files)}")

        migrations = check_migrations(CODE_DIR)
        if migrations:
            logging.info(f"Detected {len(migrations)} migration files")
        
        generate_install_scripts(DIST_DIR, today)
        generate_update_notes(DIST_DIR, migrations, today)
        generate_install_manifest(DIST_DIR)
        
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        zip_path = OUT_DIR / f"unified_auth_{today}.zip"
        if zip_path.exists():
            zip_path.unlink()
            logging.info(f"Removed existing zip: {zip_path}")
        
        create_zip(DIST_DIR, zip_path)
        logging.info(f"Created zip archive: {zip_path}")
        
        logging.info("=" * 60)
        logging.info("Packaging completed successfully!")
        logging.info("=" * 60)
        
    except Exception as e:
        logging.error(f"Packaging failed: {str(e)}", exc_info=True)
        raise


if __name__ == "__main__":
    main()