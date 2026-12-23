@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if not errorlevel 1 goto use_py
where python >nul 2>nul
if not errorlevel 1 goto use_python
echo 未找到 Python 3.8+，请先安装 Python 后重试。
exit /b 1
:use_py
py -3 deploy.py %*
exit /b %errorlevel%
:use_python
python deploy.py %*
exit /b %errorlevel%
