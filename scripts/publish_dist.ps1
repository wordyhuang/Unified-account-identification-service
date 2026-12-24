<#
统一账户认证服务 - 将 dist 目录发布到 git 的 dist 分支

说明：
  1. dist 目录位于主仓库内且被 .gitignore 忽略
  2. dist 分支保存的是 dist 目录内容（直接在分支根目录）
  3. 使用临时索引直接生成提交，不创建 worktree，不修改当前分支与 dist 目录

用法：
  .\scripts\publish_dist.ps1
  .\scripts\publish_dist.ps1 -Message "chore(dist): 发布某某版本"
  .\scripts\publish_dist.ps1 -Remote github -Branch dist
#>
[CmdletBinding()]
param(
    [string]$Remote = 'origin',
    [string]$Branch = 'dist',
    [string]$Message = '',
    [string]$DistDir = ''
)

$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot
if (-not $DistDir) { $DistDir = Join-Path $repoRoot 'dist' }
if (-not (Test-Path -LiteralPath (Join-Path $DistDir 'manage.py'))) {
    throw "未找到有效的 dist 目录：$DistDir"
}
if (-not $Message) {
    $Message = 'chore(dist): 发布 dist 部署产物（{0}）' -f (Get-Date -Format 'yyyy-MM-dd')
}

$git = (Get-Command git -ErrorAction Stop).Source
$gitDir = Join-Path $repoRoot '.git'
$tempIndex = Join-Path $env:TEMP ('uais-dist-index-' + [guid]::NewGuid().ToString('N'))
$oldIndex = $env:GIT_INDEX_FILE

function Invoke-Git {
    param([string[]]$Arguments)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = & $git -c core.quotepath=false -c safe.directory=* @Arguments 2>&1
        $exitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($exitCode -ne 0) {
        $lines = $output | ForEach-Object {
            if ($_ -is [System.Management.Automation.ErrorRecord]) { $_.Exception.Message } else { "$_" }
        }
        throw "git $($Arguments -join ' ') 执行失败（exit=$exitCode）：$($lines -join "`n")"
    }
    return $output | ForEach-Object {
        if ($_ -is [System.Management.Automation.ErrorRecord]) { $_.Exception.Message } else { "$_" }
    }
}

try {
    Write-Host "拉取远端 $Remote/$Branch ..."
    Invoke-Git @('-C', $repoRoot, 'fetch', $Remote, $Branch) | Out-Null

    # 用临时索引直接读取 dist 目录，路径相对 dist 根目录，正好对应 dist 分支根目录
    $env:GIT_INDEX_FILE = $tempIndex
    Invoke-Git @('-C', $DistDir, "--git-dir=$gitDir", "--work-tree=$DistDir", 'add', '-A', '-f', '.') | Out-Null
    $tree = ((Invoke-Git @("--git-dir=$gitDir", 'write-tree')) | Select-Object -Last 1).ToString().Trim()

    $baseTree = ((Invoke-Git @('-C', $repoRoot, 'rev-parse', 'FETCH_HEAD^{tree}')) | Select-Object -Last 1).ToString().Trim()
    if ($tree -eq $baseTree) {
        Write-Host 'dist 内容与远端分支一致，无需提交'
        return
    }

    $commit = ((Invoke-Git @("--git-dir=$gitDir", '-c', 'i18n.commitEncoding=UTF-8', 'commit-tree', $tree, '-p', 'FETCH_HEAD', '-m', $Message)) | Select-Object -Last 1).ToString().Trim()
    $short = $commit.Substring(0, 7)

    Write-Host "推送 $Remote/$Branch ..."
    Invoke-Git @('-C', $repoRoot, 'push', $Remote, "${commit}:refs/heads/$Branch") | Out-Host

    $currentBranch = ((Invoke-Git @('-C', $repoRoot, 'rev-parse', '--abbrev-ref', 'HEAD')) | Select-Object -Last 1).ToString().Trim()
    if ($currentBranch -ne $Branch) {
        Invoke-Git @('-C', $repoRoot, 'update-ref', "refs/heads/$Branch", $commit) | Out-Null
    }

    Write-Host "已发布到 $Remote/$Branch（$short）：$Message"
} finally {
    $env:GIT_INDEX_FILE = $oldIndex
    if (Test-Path -LiteralPath $tempIndex) {
        Remove-Item -LiteralPath $tempIndex -Force -ErrorAction SilentlyContinue
    }
}
