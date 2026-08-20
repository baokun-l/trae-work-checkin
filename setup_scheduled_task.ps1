<#
.SYNOPSIS
  Trae Work 每日积分自动领取 - Windows 定时任务配置脚本
.DESCRIPTION
  创建三个每日定时任务 (早/中/晚), 自动执行 Trae Work 积分签到。
  使用 schtasks 命令, 兼容 Windows 10/11。
.NOTES
  如需以管理员权限运行, 右键 PowerShell -> "以管理员身份运行" -> 执行此脚本。
#>

$ErrorActionPreference = "Stop"

Write-Host ""
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  Trae Work 定时任务配置" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host ""

# 定位 Python 和脚本
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonExe = (Get-Command python -ErrorAction SilentlyContinue).Source

if (-not $PythonExe) {
    # 尝试常见路径
    $candidates = @(
        "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
        "$env:USERPROFILE\.workbuddy\binaries\python\versions\3.13.12\python.exe"
    )
    foreach ($c in $candidates) {
        if (Test-Path $c) { $PythonExe = $c; break }
    }
}

if (-not $PythonExe) {
    Write-Host "[ERROR] 未找到 Python, 请先安装 Python 3.10+" -ForegroundColor Red
    exit 1
}

$ScriptPath = Join-Path $ScriptDir "trae_work_checkin.py"

if (-not (Test-Path $ScriptPath)) {
    Write-Host "[ERROR] 未找到脚本文件: $ScriptPath" -ForegroundColor Red
    exit 1
}

Write-Host "Python:  $PythonExe"
Write-Host "Script:  $ScriptPath"
Write-Host ""

# 任务名称前缀
$TaskPrefix = "TraeWorkCheckin"

# 四个执行时间: 早 9:00 / 中 12:30 / 晚 20:30 / 深夜 22:00(深闲时段兜底)
$Times = @(
    @{ Time = "09:00"; Label = "早" },
    @{ Time = "12:30"; Label = "中" },
    @{ Time = "20:30"; Label = "晚" },
    @{ Time = "22:00"; Label = "深夜" }
)

$Action = "`"$PythonExe`" `"$ScriptPath`" all"

foreach ($t in $Times) {
    $taskName = "$TaskPrefix_$($t.Time -replace ':','')"
    Write-Host "创建任务: $taskName (每日 $($t.Time) $($t.Label)间)" -ForegroundColor Yellow

    $result = schtasks /Create /TN $taskName /TR $Action /SC DAILY /ST $t.Time /F 2>&1

    if ($LASTEXITCODE -eq 0) {
        Write-Host "  [OK] 任务创建成功" -ForegroundColor Green
    } else {
        Write-Host "  [FAIL] 任务创建失败: $result" -ForegroundColor Red
        Write-Host "  提示: 如果提示权限不足, 请以管理员身份运行 PowerShell" -ForegroundColor DarkYellow
    }
    Write-Host ""
}

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  定时任务配置完成!" -ForegroundColor Green
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host ""
Write-Host "管理命令:" -ForegroundColor White
Write-Host "  查看任务:   schtasks /Query /TN TraeWorkCheckin_*"
Write-Host "  手动触发:   schtasks /Run /TN TraeWorkCheckin_0900"
Write-Host "  删除单个:   schtasks /Delete /TN TraeWorkCheckin_0900 /F"
Write-Host "  删除全部:"
Write-Host '    Get-ScheduledTask -TaskName "TraeWorkCheckin_*" | Unregister-ScheduledTask -Confirm:$false'
Write-Host ""
Write-Host "日志位置:" -ForegroundColor White
Write-Host "  $ScriptDir\logs\"
Write-Host ""
Write-Host "下一步:" -ForegroundColor White
Write-Host "  1. 先执行登录: python `"$ScriptPath`" login"
Write-Host "  2. 验证签到:   python `"$ScriptPath`" checkin"
Write-Host "  3. 查看状态:   python `"$ScriptPath`" status"
Write-Host ""
