<#
.SYNOPSIS
    ScholarDefense Pipeline 停止脚本：清理 8000 / 8001 端口及已记录的双服务进程。
#>
param(
    [switch]$Silent,
    [switch]$NoPause
)

$ErrorActionPreference = "Continue"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PidFile = Join-Path $ProjectRoot "logs\service_pids.json"
$Ports = @(8000, 8001)

function Get-ListeningPidsByPort {
    param([int[]]$TargetPorts)
    $pids = New-Object System.Collections.Generic.HashSet[int]

    # 优先使用 Get-NetTCPConnection
    try {
        $conns = Get-NetTCPConnection -State Listen -ErrorAction Stop | Where-Object { $TargetPorts -contains $_.LocalPort }
        foreach ($c in $conns) {
            if ($c.OwningProcess -gt 0) { [void]$pids.Add([int]$c.OwningProcess) }
        }
    } catch {
        # 兜底使用 netstat -ano
        $lines = netstat -ano -p tcp 2>$null
        foreach ($line in $lines) {
            foreach ($p in $TargetPorts) {
                if ($line -match "LISTENING\s+(\d+)\s*$" -and $line -match "[:\.]$p\s+") {
                    $pidVal = [int]$Matches[1]
                    if ($pidVal -gt 0) { [void]$pids.Add($pidVal) }
                }
            }
        }
    }
    return @($pids)
}

$killedCount = 0
$allTargetPids = New-Object System.Collections.Generic.HashSet[int]

# 1. 收集 PID 文件中记录的进程
if (Test-Path $PidFile) {
    try {
        $meta = Get-Content -Path $PidFile -Raw -Encoding UTF8 | ConvertFrom-Json
        foreach ($prop in @("presenton_mcp_pid", "orchestrator_pid")) {
            $val = $meta.$prop
            if ($val -and [int]$val -gt 0) {
                [void]$allTargetPids.Add([int]$val)
            }
        }
    } catch {}
    Remove-Item -Path $PidFile -Force -ErrorAction SilentlyContinue
}

# 2. 收集正在监听 8000 / 8001 端口的残留进程
foreach ($p in (Get-ListeningPidsByPort -TargetPorts $Ports)) {
    [void]$allTargetPids.Add($p)
}

# 3. 逐一终止进程（排除当前自身进程）
foreach ($targetPid in $allTargetPids) {
    if ($targetPid -eq $PID) { continue }
    $proc = Get-Process -Id $targetPid -ErrorAction SilentlyContinue
    if ($proc) {
        try {
            Stop-Process -Id $targetPid -Force -ErrorAction Stop
            $killedCount++
            if (-not $Silent) {
                Write-Host "  [已停止] 进程 $($proc.ProcessName) (PID: $targetPid)" -ForegroundColor Yellow
            }
        } catch {
            # 若父进程终止时已同步退出该子进程，则视为已清理，不输出多余警告
            if (Get-Process -Id $targetPid -ErrorAction SilentlyContinue) {
                if (-not $Silent) {
                    Write-Host "  [警告] 无法停止 PID ${targetPid}: $($_.Exception.Message)" -ForegroundColor Red
                }
            }
        }
    }
}

# 等待端口彻底释放（最多 3 秒）
for ($i = 0; $i -lt 15; $i++) {
    $remain = Get-ListeningPidsByPort -TargetPorts $Ports
    if ($remain.Count -eq 0) { break }
    Start-Sleep -Milliseconds 200
}

if (-not $Silent) {
    if ($killedCount -gt 0) {
        Write-Host "`n已清理 $killedCount 个服务进程，端口 8000 / 8001 已释放。" -ForegroundColor Green
    } else {
        Write-Host "当前未发现运行中的 8000 / 8001 服务进程。" -ForegroundColor Cyan
    }
}
