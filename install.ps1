# 统一账户认证服务 - Windows 部署入口（调用 deploy.py，幂等）
Set-Location -LiteralPath $PSScriptRoot
$py = Get-Command python -ErrorAction SilentlyContinue
if ($py) { & python (Join-Path $PSScriptRoot 'deploy.py') @args; exit $LASTEXITCODE }
$py = Get-Command py -ErrorAction SilentlyContinue
if ($py) { & py -3 (Join-Path $PSScriptRoot 'deploy.py') @args; exit $LASTEXITCODE }
Write-Host '未找到 Python 3.8+，请先安装 Python 后重试。'
exit 1
