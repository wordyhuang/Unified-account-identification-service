<#
统一账户认证服务 - dist 分支自动同步部署（Windows PowerShell 版本）

功能：
  1. 检查远端 dist 分支是否有变更
  2. 有变更则更新代码到脚本所在目录（可用 -DeployDir 或 DEPLOY_DIR 覆盖）
  3. 更新完成后执行 install.ps1 / install.bat / install.sh（Windows 优先前两者）
  4. 注册 Windows 计划任务：SYSTEM 账户，开机后每 5 分钟执行一次

用法（PowerShell）：
  .\dist_auto_deploy.ps1
  .\dist_auto_deploy.ps1 -SkipInstall
  .\dist_auto_deploy.ps1 -InstallService
  .\dist_auto_deploy.ps1 -UninstallService

用法（cmd）：
  powershell -NoProfile -ExecutionPolicy Bypass -File .\dist_auto_deploy.ps1
  powershell -NoProfile -ExecutionPolicy Bypass -File .\dist_auto_deploy.ps1 -SkipInstall
  powershell -NoProfile -ExecutionPolicy Bypass -File .\dist_auto_deploy.ps1 -InstallService

环境变量：
  DIST_REPO_URL   仓库地址，默认 https://gitee.com/wordy_huang/uais.git
  DIST_BRANCH     分支名，默认 dist
  DEPLOY_DIR      代码更新目录，默认脚本所在目录
  SKIP_INSTALL    设为 1 时只更新代码，不执行安装脚本
  INSTALL_COMMAND 自定义安装命令（PowerShell 命令）
#>
[CmdletBinding()]
param(
    [switch]$Run,
    [switch]$InstallService,
    [switch]$UninstallService,
    [switch]$SkipInstall,
    [switch]$Help,
    [string]$RepoUrl = $env:DIST_REPO_URL,
    [string]$Branch = $env:DIST_BRANCH,
    [string]$DeployDir = $env:DEPLOY_DIR,
    [string]$InstallCommand = $env:INSTALL_COMMAND
)

$ErrorActionPreference = 'Continue'

if (-not $RepoUrl) { $RepoUrl = 'https://gitee.com/wordy_huang/uais.git' }
if (-not $Branch) { $Branch = 'dist' }
if (-not $DeployDir) { $DeployDir = $PSScriptRoot }
if ($env:SKIP_INSTALL -eq '1') { $SkipInstall = $true }

$DeployDir = [System.IO.Path]::GetFullPath($DeployDir)
$ScriptPath = $PSCommandPath
if (-not $ScriptPath) { $ScriptPath = (Resolve-Path -LiteralPath $MyInvocation.MyCommand.Path).Path }

$WindowsTaskName = 'UnifiedAuthDistAutoDeploy'
$StateDir = Join-Path $DeployDir '.dist_sync'
$CacheDir = Join-Path $StateDir 'repo'
$ShaFile = Join-Path $StateDir 'last_sha'
$LogDir = Join-Path $DeployDir 'logs'
$LogFile = Join-Path $LogDir 'dist_auto_deploy.log'
$LockDir = Join-Path $StateDir 'deploy.lock'
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Show-Usage {
    Write-Host @'
用法：powershell -NoProfile -ExecutionPolicy Bypass -File dist_auto_deploy.ps1 [选项]

选项：
  -Run                执行一次同步（默认行为，供计划任务调用）
  -SkipInstall        只更新代码，不执行安装脚本
  -InstallService     注册 Windows 计划任务（每 5 分钟执行一次，需管理员）
  -UninstallService   卸载 Windows 计划任务（需管理员）
  -RepoUrl <地址>     仓库地址，默认 https://gitee.com/wordy_huang/uais.git
  -Branch <分支>      分支名，默认 dist
  -DeployDir <目录>   代码更新目录，默认脚本所在目录
  -InstallCommand <命令> 自定义安装命令（PowerShell 命令）
  -Help               显示本帮助
'@
}

function Ensure-Dir {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) {
        New-Item -ItemType Directory -Path $Path -Force | Out-Null
    }
}

function Write-Log {
    param([string]$Message)
    $line = "[{0}] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Write-Host $line
    try {
        [System.IO.File]::AppendAllText($LogFile, $line + [Environment]::NewLine, $Utf8NoBom)
    } catch {
        # 日志写入失败不影响主流程
    }
}

function Find-Git {
    $cmd = Get-Command git.exe -ErrorAction SilentlyContinue
    if (-not $cmd) { $cmd = Get-Command git -ErrorAction SilentlyContinue }
    if ($cmd) { return $cmd.Source }
    $candidates = @()
    if ($env:ProgramFiles) { $candidates += (Join-Path $env:ProgramFiles 'Git\cmd\git.exe') }
    if ($env:ProgramFiles) { $candidates += (Join-Path $env:ProgramFiles 'Git\bin\git.exe') }
    if (${env:ProgramFiles(x86)}) { $candidates += (Join-Path ${env:ProgramFiles(x86)} 'Git\cmd\git.exe') }
    foreach ($path in $candidates) {
        if ($path -and (Test-Path -LiteralPath $path)) { return $path }
    }
    return $null
}

function Find-Bash {
    if ($env:ProgramFiles) {
        $gitBash = Join-Path $env:ProgramFiles 'Git\bin\bash.exe'
        if (Test-Path -LiteralPath $gitBash) { return $gitBash }
    }
    if (${env:ProgramFiles(x86)}) {
        $gitBash = Join-Path ${env:ProgramFiles(x86)} 'Git\bin\bash.exe'
        if (Test-Path -LiteralPath $gitBash) { return $gitBash }
    }
    $cmd = Get-Command bash.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

function Invoke-Git {
    param(
        [string]$GitPath,
        [string[]]$Arguments,
        [switch]$CaptureOutput
    )
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        if ($CaptureOutput) {
            $output = & $GitPath -c safe.directory=* -c core.autocrlf=false @Arguments 2>&1
            $code = $LASTEXITCODE
            $lines = foreach ($item in $output) {
                if ($item -is [System.Management.Automation.ErrorRecord]) {
                    $item.Exception.Message
                } else {
                    "$item"
                }
            }
            return [pscustomobject]@{ ExitCode = $code; Output = ($lines -join "`n") }
        }
        & $GitPath -c safe.directory=* -c core.autocrlf=false @Arguments | Out-Host
        return [pscustomobject]@{ ExitCode = $LASTEXITCODE; Output = '' }
    } finally {
        $ErrorActionPreference = $old
    }
}

function Enter-Lock {
    Ensure-Dir $StateDir
    $pidFile = Join-Path $LockDir 'pid'
    try {
        New-Item -ItemType Directory -Path $LockDir -ErrorAction Stop | Out-Null
        [System.IO.File]::WriteAllText($pidFile, "$PID", $Utf8NoBom)
        return $true
    } catch {
        # 锁目录已存在，检查持有者进程是否仍在运行
    }

    $holder = ''
    if (Test-Path -LiteralPath $pidFile) {
        try {
            $holder = ([System.IO.File]::ReadAllText($pidFile)).Trim()
        } catch {
            $holder = ''
        }
    }
    if ($holder -match '^\d+$') {
        $proc = Get-Process -Id ([int]$holder) -ErrorAction SilentlyContinue
        if ($proc) { return $false }
    }

    # 清理异常退出残留的锁后重试一次
    Remove-Item -LiteralPath $LockDir -Recurse -Force -ErrorAction SilentlyContinue
    try {
        New-Item -ItemType Directory -Path $LockDir -ErrorAction Stop | Out-Null
        [System.IO.File]::WriteAllText($pidFile, "$PID", $Utf8NoBom)
        return $true
    } catch {
        return $false
    }
}

function Exit-Lock {
    try {
        if (-not (Test-Path -LiteralPath $LockDir)) { return }
        $pidFile = Join-Path $LockDir 'pid'
        $holder = ''
        if (Test-Path -LiteralPath $pidFile) {
            $holder = ([System.IO.File]::ReadAllText($pidFile)).Trim()
        }
        if (-not $holder -or $holder -eq "$PID") {
            Remove-Item -LiteralPath $LockDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    } catch {
        # 释放锁失败不影响退出
    }
}

function Invoke-Install {
    if ($SkipInstall) {
        Write-Log 'SKIP_INSTALL，跳过安装脚本'
        return 0
    }

    Push-Location -LiteralPath $DeployDir
    try {
        if ($InstallCommand) {
            Write-Log "执行自定义安装命令: $InstallCommand"
            $global:LASTEXITCODE = 0
            & powershell.exe -NoProfile -ExecutionPolicy Bypass -Command $InstallCommand | Out-Host
            return $LASTEXITCODE
        }

        $installPs1 = Join-Path $DeployDir 'install.ps1'
        if (Test-Path -LiteralPath $installPs1) {
            Write-Log '执行 install.ps1'
            $global:LASTEXITCODE = 0
            & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $installPs1 | Out-Host
            return $LASTEXITCODE
        }

        $installBat = Join-Path $DeployDir 'install.bat'
        if (Test-Path -LiteralPath $installBat) {
            Write-Log '执行 install.bat'
            $global:LASTEXITCODE = 0
            & cmd.exe /c $installBat | Out-Host
            return $LASTEXITCODE
        }

        $installSh = Join-Path $DeployDir 'install.sh'
        if (Test-Path -LiteralPath $installSh) {
            $bash = Find-Bash
            if (-not $bash) {
                Write-Log '未找到 Git Bash，无法执行 install.sh'
                return 1
            }
            Write-Log '执行 install.sh'
            $global:LASTEXITCODE = 0
            & $bash ./install.sh | Out-Host
            return $LASTEXITCODE
        }

        Write-Log '未找到安装脚本（install.ps1 / install.bat / install.sh）'
        return 1
    } finally {
        Pop-Location
    }
}

function Invoke-Sync {
    Ensure-Dir $StateDir
    Ensure-Dir $LogDir
    $env:GIT_TERMINAL_PROMPT = '0'

    $git = Find-Git
    if (-not $git) {
        Write-Log '未找到 git 命令，请先安装 Git 并加入 PATH'
        return 1
    }

    Write-Log "检查远端分支 $Branch"

    $ls = Invoke-Git -GitPath $git -Arguments @('ls-remote', $RepoUrl, "refs/heads/$Branch") -CaptureOutput
    if ($ls.ExitCode -ne 0) {
        Write-Log "无法获取远端分支 $Branch，请检查网络或仓库地址：$($ls.Output)"
        return 1
    }

    $remoteSha = ''
    foreach ($line in ($ls.Output -split "`r?`n")) {
        $trim = $line.Trim()
        if ($trim) {
            $remoteSha = ($trim -split '\s+')[0]
            break
        }
    }
    if (-not $remoteSha) {
        Write-Log "远端分支 $Branch 不存在或为空，请检查仓库地址"
        return 1
    }

    $lastSha = ''
    if (Test-Path -LiteralPath $ShaFile) {
        try {
            $lastSha = ([System.IO.File]::ReadAllText($ShaFile)).Trim()
        } catch {
            $lastSha = ''
        }
    }

    if ($remoteSha -eq $lastSha) {
        Write-Log "无变更（$($remoteSha.Substring(0, 8))），跳过更新"
        return 0
    }

    $oldShort = $lastSha
    if ($oldShort.Length -ge 8) { $oldShort = $oldShort.Substring(0, 8) }
    Write-Log "检测到变更：$oldShort -> $($remoteSha.Substring(0, 8))"

    if (-not (Test-Path -LiteralPath (Join-Path $CacheDir '.git'))) {
        Ensure-Dir $CacheDir
        $init = Invoke-Git -GitPath $git -Arguments @('-C', $CacheDir, 'init', '-q') -CaptureOutput
        if ($init.ExitCode -ne 0) {
            Write-Log "初始化缓存仓库失败：$($init.Output)"
            return 1
        }
    }

    $fetch = Invoke-Git -GitPath $git -Arguments @('-C', $CacheDir, 'fetch', '--depth', '1', $RepoUrl, "refs/heads/$Branch") -CaptureOutput
    if ($fetch.ExitCode -ne 0) {
        Write-Log "拉取远端分支失败：$($fetch.Output)"
        return 1
    }

    # 只导出分支内受版本控制的文件，覆盖更新到目标目录，
    # 不会触碰 .env、logs、.dist_sync 以及当前脚本
    Write-Log "更新代码到 $DeployDir"
    $gitDir = Join-Path $CacheDir '.git'
    $update = Invoke-Git -GitPath $git -Arguments @('-C', $DeployDir, "--git-dir=$gitDir", "--work-tree=$DeployDir", 'checkout', '-f', 'FETCH_HEAD', '--', '.') -CaptureOutput
    if ($update.ExitCode -ne 0) {
        Write-Log "更新代码失败：$($update.Output)"
        return 1
    }

    $installCode = Invoke-Install
    if ($installCode -ne 0) {
        Write-Log "安装脚本执行失败（exit=$installCode），未记录本次提交，下次将重试"
        return 1
    }

    # 只有安装脚本执行成功才记录本次提交，失败时下次仍会重试
    $tmpShaFile = "$ShaFile.tmp"
    [System.IO.File]::WriteAllText($tmpShaFile, $remoteSha + [Environment]::NewLine, $Utf8NoBom)
    if (Test-Path -LiteralPath $ShaFile) {
        Remove-Item -LiteralPath $ShaFile -Force -ErrorAction SilentlyContinue
    }
    Move-Item -LiteralPath $tmpShaFile -Destination $ShaFile -Force
    Write-Log "更新完成（$($remoteSha.Substring(0, 8))）"
    return 0
}

function Test-IsAdmin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Install-Service {
    if (-not (Test-IsAdmin)) {
        Write-Host '请以管理员身份运行 PowerShell 或 cmd 后执行 -InstallService' -ForegroundColor Red
        return 1
    }

    Ensure-Dir $StateDir
    $psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    if (-not (Test-Path -LiteralPath $psExe)) { $psExe = 'powershell.exe' }
    $schtasks = Join-Path $env:SystemRoot 'System32\schtasks.exe'
    $arguments = '-NoProfile -ExecutionPolicy Bypass -File "{0}" -RepoUrl "{1}" -Branch "{2}" -DeployDir "{3}" -Run' -f $ScriptPath, $RepoUrl, $Branch, $DeployDir
    if ($SkipInstall) { $arguments += ' -SkipInstall' }
    $escapedCommand = [System.Security.SecurityElement]::Escape($psExe)
    $escapedArguments = [System.Security.SecurityElement]::Escape($arguments)

    # 通过任务 XML 注册，避免命令行 /TR 长度与引号转义限制
    $taskXml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
    <BootTrigger>
      <Enabled>true</Enabled>
      <Repetition>
        <Interval>PT5M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
    </BootTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>S-1-5-18</UserId>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Actions Context="Author">
    <Exec>
      <Command>$escapedCommand</Command>
      <Arguments>$escapedArguments</Arguments>
    </Exec>
  </Actions>
</Task>
"@
    $taskXmlPath = Join-Path $StateDir 'task.xml'
    try {
        [System.IO.File]::WriteAllText($taskXmlPath, $taskXml, [System.Text.Encoding]::Unicode)
        & $schtasks /Create /TN $WindowsTaskName /XML $taskXmlPath /F | Out-Host
        $createExit = $LASTEXITCODE
    } finally {
        Remove-Item -LiteralPath $taskXmlPath -Force -ErrorAction SilentlyContinue
    }

    if ($createExit -ne 0) {
        Write-Host "创建 Windows 计划任务失败（exit=$createExit），请确认已以管理员身份运行" -ForegroundColor Red
        return 1
    }

    Write-Host "已安装 Windows 计划任务：$WindowsTaskName（SYSTEM 账户，开机后每 5 分钟执行一次）"
    Write-Host "立即执行一次：schtasks /Run /TN $WindowsTaskName"
    Write-Host "查看任务状态：schtasks /Query /TN $WindowsTaskName /FO LIST"
    Write-Host "查看日志文件：$LogFile"
    return 0
}

function Uninstall-Service {
    if (-not (Test-IsAdmin)) {
        Write-Host '请以管理员身份运行 PowerShell 或 cmd 后执行 -UninstallService' -ForegroundColor Red
        return 1
    }

    $schtasks = Join-Path $env:SystemRoot 'System32\schtasks.exe'
    & $schtasks /Query /TN $WindowsTaskName *> $null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Windows 计划任务 $WindowsTaskName 不存在，无需卸载"
        return 0
    }

    & $schtasks /Delete /TN $WindowsTaskName /F | Out-Host
    $deleteExit = $LASTEXITCODE
    if ($deleteExit -ne 0) {
        Write-Host "卸载 Windows 计划任务失败（exit=$deleteExit）" -ForegroundColor Red
        return 1
    }

    Write-Host "已卸载 Windows 计划任务 $WindowsTaskName"
    return 0
}

if ($Help) {
    Show-Usage
    exit 0
}

if ($InstallService -and $UninstallService) {
    Write-Host '-InstallService 与 -UninstallService 不能同时使用' -ForegroundColor Red
    exit 1
}

if ($InstallService) {
    exit (Install-Service)
}

if ($UninstallService) {
    exit (Uninstall-Service)
}

Ensure-Dir $DeployDir
Ensure-Dir $StateDir
Ensure-Dir $LogDir

if (-not (Enter-Lock)) {
    Write-Log '已有同步任务在运行，本次跳过'
    exit 0
}

$exitCode = 0
try {
    $exitCode = Invoke-Sync
} catch {
    Write-Log "执行失败：$($_.Exception.Message)"
    $exitCode = 1
} finally {
    Exit-Lock
}
exit $exitCode
