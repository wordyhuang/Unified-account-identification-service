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
DEPLOY_TEMPLATE = BASE_DIR / "scripts" / "deploy_template.py"

# 打包时只拷贝 AI 对接路由文档：开发路由主文档 + document/apis/ 下 6 份无版本号 API 清单（始终最新版）
# + 管理员后台操作手册（部署运维使用）+ 企业微信登录编码指引（租户接入使用）
# 不拷贝 document/ 下的其他设计文档（需求规格、实现计划、企业微信设计等仅留本地开发用）
ROUTE_DOCS = [
    DOC_DIR / "管理员后台操作手册_v1.1.md",
    DOC_DIR / "企业微信登录编码指引_v1.0.md",
    DOC_DIR / "apis" / "API_01_AUTH.md",
    DOC_DIR / "apis" / "API_02_OPEN.md",
    DOC_DIR / "apis" / "API_03_ADMIN.md",
    DOC_DIR / "apis" / "API_04_SUPERADMIN.md",
    DOC_DIR / "apis" / "API_05_PUBLIC.md",
    DOC_DIR / "apis" / "API_06_WEWORK.md",
]

INCLUDE_PATTERNS = [
    "*.py",
    "*.json",
    "*.yml",
    "*.yaml",
    "*.md",
    "*.sh",
    "*.sql",
    "*.ini",
    "*.env.example",
    "*.html",
    "*.css",
    "*.js",
    "*.svg",
    "*.woff",
    "*.woff2",
    "*.ttf",
    "*.eot",
    "*.ico",
    "*.map",
    "LICENSE*",
    "README*",
]

EXCLUDE_DIRS = [
    "__pycache__",
    ".git",
    ".trae",
    "node_modules",
    "tests",
    ".pytest_cache",
    ".tox",
    "venv",
    "env",
]

EXCLUDE_FILES = [
    ".gitignore",
    ".env",
    "*.pyc",
    "*.pyo",
    "*.egg-info",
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


def generate_deploy_scripts(dist_dir, today):
    """生成跨平台部署脚本（Windows / Linux），部署包内可直接执行，幂等。"""
    if not DEPLOY_TEMPLATE.exists():
        raise FileNotFoundError(f"部署脚本模板不存在: {DEPLOY_TEMPLATE}")

    deploy_py = dist_dir / "deploy.py"
    content = DEPLOY_TEMPLATE.read_text(encoding="utf-8")
    deploy_py.write_text(content, encoding="utf-8")
    logging.info(f"Generated deploy script: {deploy_py.relative_to(dist_dir)}")

    deploy_sh = dist_dir / "deploy.sh"
    sh_content = (
        "#!/usr/bin/env bash\n"
        "# 统一账户认证服务 - Linux 一键部署入口（由 deploy.py 实现，幂等，可重复执行）\n"
        "# 用法：bash deploy.sh [选项]，可用选项见 python3 deploy.py --help\n"
        "set -e\n"
        "cd \"$(dirname \"$0\")\"\n"
        "if command -v python3 >/dev/null 2>&1 && python3 -c \"import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)\" >/dev/null 2>&1; then\n"
        "    exec python3 deploy.py \"$@\"\n"
        "elif command -v python >/dev/null 2>&1 && python -c \"import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)\" >/dev/null 2>&1; then\n"
        "    exec python deploy.py \"$@\"\n"
        "else\n"
        "    echo \"未找到 Python 3.8+，请先安装 Python 后重试\" >&2\n"
        "    exit 1\n"
        "fi\n"
    )
    deploy_sh.write_text(sh_content, encoding="utf-8", newline="\n")
    logging.info(f"Generated deploy script: {deploy_sh.relative_to(dist_dir)}")

    deploy_bat = dist_dir / "deploy.bat"
    bat_content = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "setlocal\r\n"
        "cd /d \"%~dp0\"\r\n"
        "where py >nul 2>nul\r\n"
        "if not errorlevel 1 goto use_py\r\n"
        "where python >nul 2>nul\r\n"
        "if not errorlevel 1 goto use_python\r\n"
        "echo 未找到 Python 3.8+，请先安装 Python 后重试。\r\n"
        "exit /b 1\r\n"
        ":use_py\r\n"
        "py -3 deploy.py %*\r\n"
        "exit /b %errorlevel%\r\n"
        ":use_python\r\n"
        "python deploy.py %*\r\n"
        "exit /b %errorlevel%\r\n"
    )
    deploy_bat.write_text(bat_content, encoding="utf-8", newline="")
    logging.info(f"Generated deploy script: {deploy_bat.relative_to(dist_dir)}")

    # 兼容 Windows 自动部署脚本（优先查找 install.ps1 / install.bat）
    install_ps1 = dist_dir / "install.ps1"
    ps1_content = (
        "# 统一账户认证服务 - Windows 部署入口（调用 deploy.py，幂等）\n"
        "Set-Location -LiteralPath $PSScriptRoot\n"
        "$py = Get-Command python -ErrorAction SilentlyContinue\n"
        "if ($py) { & python (Join-Path $PSScriptRoot 'deploy.py') @args; exit $LASTEXITCODE }\n"
        "$py = Get-Command py -ErrorAction SilentlyContinue\n"
        "if ($py) { & py -3 (Join-Path $PSScriptRoot 'deploy.py') @args; exit $LASTEXITCODE }\n"
        "Write-Host '未找到 Python 3.8+，请先安装 Python 后重试。'\n"
        "exit 1\n"
    )
    # Windows PowerShell 5.1 需 UTF-8 BOM 才能正确解析中文，否则会按系统代码页解码导致语法错误
    install_ps1.write_text(ps1_content, encoding="utf-8-sig")
    logging.info(f"Generated deploy script: {install_ps1.relative_to(dist_dir)}")

    install_bat = dist_dir / "install.bat"
    install_bat.write_text(
        "@echo off\r\ncall \"%~dp0deploy.bat\" %*\r\nexit /b %errorlevel%\r\n",
        encoding="utf-8",
        newline="",
    )
    logging.info(f"Generated deploy script: {install_bat.relative_to(dist_dir)}")

    return [deploy_py, deploy_sh, deploy_bat, install_ps1, install_bat]


def generate_deploy_manifest(dist_dir):
    """生成部署清单，供 deploy.py 清理旧版本残留的迁移文件。"""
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
    manifest_file = dist_dir / "deploy_manifest.json"
    manifest_file.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    logging.info(f"Generated deploy manifest: {manifest_file.relative_to(dist_dir)} ({len(migrations)} migrations)")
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
    
    notes.append("【一键部署脚本】")
    notes.append("部署包已生成跨平台部署脚本（Windows / Linux 通用，幂等，可重复执行）：")
    notes.append("  Linux   : bash deploy.sh")
    notes.append("  Windows : deploy.bat")
    notes.append("  通用    : python deploy.py")
    notes.append("脚本依次完成：检查 Python -> 准备虚拟环境 -> 安装/更新依赖")
    notes.append("  -> 生成或检查 .env -> 数据库迁移 -> 初始化基础数据")
    notes.append("  -> 收集静态文件 -> 启动/重启服务，并在结束时输出结果与手动操作提示。")
    notes.append("常用参数：--host 域名 --db-mysql --db-name 库名 --db-user 用户 --db-password 密码")
    notes.append("  --port 8001 --skip-deps --no-service --force-env（详见 python deploy.py --help）")
    notes.append("")
    notes.append("【部署步骤】")
    notes.append("1. 备份现有数据库和配置文件（.env）")
    notes.append("2. 停止服务")
    notes.append("3. 替换文件（.env 不在包内，不会被覆盖）")
    notes.append("4. 执行一键部署脚本（自动完成迁移、初始化、静态文件与服务重启）")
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
        
        generate_deploy_scripts(DIST_DIR, today)
        generate_update_notes(DIST_DIR, migrations, today)
        generate_deploy_manifest(DIST_DIR)
        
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