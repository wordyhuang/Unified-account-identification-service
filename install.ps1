# 统一账户认证服务 - Windows 安装维护入口
# 用法：.\install.ps1 [选项]（所有依赖安装和运行均使用项目根目录 .venv）
# LinITOM 维护中心调用时自动读取 APP_RELEASE_DIR / APP_SHARED_DIR，成功输出 INSTALL_COMPLETE
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = 'utf-8'
Set-Location -LiteralPath $PSScriptRoot
$venvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $venvPython)) {
    Write-Host '[准备] 未发现本地虚拟环境 .venv，正在创建...'
    $bootstrap = $null
    $candidates = @(
        @{ Name = 'py'; Args = @('-3') },
        @{ Name = 'python'; Args = @() }
    )
    foreach ($item in $candidates) {
        if (-not (Get-Command $item['Name'] -ErrorAction SilentlyContinue)) { continue }
        $probeArgs = @()
        $probeArgs += $item['Args']
        $probeArgs += @('-c', 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)')
        & $item['Name'] @probeArgs *> $null
        if ($LASTEXITCODE -eq 0) { $bootstrap = $item; break }
    }
    if (-not $bootstrap) {
        Write-Host '[FAIL] 未找到 Python 3.8+，请先安装 Python 3.8+ 并加入 PATH 后重试。'
        exit 1
    }
    $createArgs = @()
    $createArgs += $bootstrap['Args']
    $createArgs += @('-m', 'venv', '.venv')
    & $bootstrap['Name'] @createArgs
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $venvPython)) {
        Write-Host '[FAIL] 创建本地虚拟环境 .venv 失败。'
        exit 1
    }
    Write-Host '[OK] 本地虚拟环境 .venv 创建完成'
}
Write-Host "[执行] 使用本地 .venv Python 执行安装维护：$venvPython"
& $venvPython (Join-Path $PSScriptRoot 'install.py') @args
exit $LASTEXITCODE
