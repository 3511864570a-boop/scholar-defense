<#
.SYNOPSIS
    ScholarDefense Pipeline 一键启动驱动脚本：
    清理 8000/8001 残留端口 -> 激活虚拟环境 -> 拉起双服务 -> 轮询 /health 就绪 -> 打开默认浏览器 -> 常驻控制窗。
#>
param(
    [switch]$NoBrowser,
    [switch]$NoPause,
    [int]$TimeoutSeconds = 30
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ProjectRoot

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  ScholarDefense Pipeline · 科研答辩全自动工作站 启动器" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "工作目录: $ProjectRoot" -ForegroundColor DarkGray

# 1. 自动查找并激活项目虚拟环境（优先 .venv，其次 venv）
$PythonExe = $null
$VenvDir = $null
foreach ($candidate in @(".venv", "venv")) {
    $candDir = Join-Path $ProjectRoot $candidate
    $candPy = Join-Path $candDir "Scripts\python.exe"
    if (Test-Path $candPy) {
        $VenvDir = $candDir
        $PythonExe = $candPy
        break
    }
}

if (-not $PythonExe) {
    Write-Host "`n[错误] 未检测到项目虚拟环境 (.venv 或 venv)！" -ForegroundColor Red
    Write-Host "请先在项目根目录创建虚拟环境并执行: pip install -r requirements.txt" -ForegroundColor Yellow
    exit 1
}

$env:VIRTUAL_ENV = $VenvDir
$env:PATH = "$(Join-Path $VenvDir 'Scripts');$env:PATH"
$env:PYTHONUTF8 = "1"
$env:HF_HUB_DISABLE_SYMLINKS_WARNING = "1"
if (-not $env:HF_ENDPOINT) {
    $env:HF_ENDPOINT = "https://hf-mirror.com"
}
Write-Host "[1/4] 已定位虚拟环境: $PythonExe" -ForegroundColor Green

# 2. 启动前清理可能残留占用 8000 / 8001 端口的旧进程
Write-Host "[2/4] 检查并清理 8000 / 8001 残留端口..." -ForegroundColor Yellow
$StopScript = Join-Path $ProjectRoot "stop_dev.ps1"
if (Test-Path $StopScript) {
    & $StopScript -NoPause
}

# 3. 准备日志目录并分别拉起 Presenton FastMCP (:8001) 与 Orchestrator (:8000)
$LogDir = Join-Path $ProjectRoot "logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

$McpOutLog = Join-Path $LogDir "presenton_mcp_8001.out.log"
$McpErrLog = Join-Path $LogDir "presenton_mcp_8001.err.log"
$OrchOutLog = Join-Path $LogDir "orchestrator_8000.out.log"
$OrchErrLog = Join-Path $LogDir "orchestrator_8000.err.log"
$PidFile = Join-Path $LogDir "service_pids.json"

Write-Host "[3/4] 正在后台拉起双服务..." -ForegroundColor Yellow

$mcpProc = Start-Process -FilePath $PythonExe `
    -ArgumentList "-m", "mcp_wrappers.presenton_mcp" `
    -WorkingDirectory $ProjectRoot `
    -RedirectStandardOutput $McpOutLog `
    -RedirectStandardError $McpErrLog `
    -WindowStyle Hidden `
    -PassThru

$orchProc = Start-Process -FilePath $PythonExe `
    -ArgumentList "-m", "uvicorn", "orchestrator.main:app", "--host", "127.0.0.1", "--port", "8000" `
    -WorkingDirectory $ProjectRoot `
    -RedirectStandardOutput $OrchOutLog `
    -RedirectStandardError $OrchErrLog `
    -WindowStyle Hidden `
    -PassThru

@{
    started_at        = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
    presenton_mcp_pid = $mcpProc.Id
    orchestrator_pid  = $orchProc.Id
} | ConvertTo-Json | Set-Content -Path $PidFile -Encoding UTF8

Write-Host "  - Presenton FastMCP (:8001) 已启动, PID = $($mcpProc.Id)" -ForegroundColor Gray
Write-Host "  - Orchestrator 主服务 (:8000) 已启动, PID = $($orchProc.Id)" -ForegroundColor Gray

# 4. 智能轮询检测服务真正就绪（30 秒超时保护，原生 .NET 绕过系统代理）
Write-Host "[4/4] 正在轮询等待服务就绪 (最长 ${TimeoutSeconds} 秒)..." -ForegroundColor Yellow

function Test-LocalHealthUrl {
    param([string]$Url, [int]$TimeoutMs = 2000)
    try {
        $req = [System.Net.HttpWebRequest]::Create($Url)
        $req.Method = "GET"
        $req.Timeout = $TimeoutMs
        $req.ReadWriteTimeout = $TimeoutMs
        $req.Proxy = $null
        $resp = $req.GetResponse()
        $code = [int]$resp.StatusCode
        $resp.Close()
        return ($code -eq 200)
    } catch {
        return $false
    }
}

$deadline = (Get-Date).AddSeconds($TimeoutSeconds)
$mcpOk = $false
$orchOk = $false

while ((Get-Date) -lt $deadline) {
    if (-not $mcpOk) {
        $mcpOk = Test-LocalHealthUrl -Url "http://127.0.0.1:8001/health" -TimeoutMs 2000
    }
    if (-not $orchOk) {
        $orchOk = Test-LocalHealthUrl -Url "http://127.0.0.1:8000/health" -TimeoutMs 3000
    }
    if ($mcpOk -and $orchOk) { break }
    Start-Sleep -Milliseconds 500
}

if (-not ($mcpOk -and $orchOk)) {
    Write-Host "`n[超时警告] 服务在 ${TimeoutSeconds} 秒内未完全就绪 (mcp_8001=$mcpOk, orch_8000=$orchOk)！" -ForegroundColor Red
    Write-Host "请查看以下日志文件排查错误：" -ForegroundColor Yellow
    Write-Host "  - Orchestrator 日志: $OrchErrLog" -ForegroundColor White
    Write-Host "  - FastMCP 日志     : $McpErrLog" -ForegroundColor White
    if (Test-Path $OrchErrLog) {
        Write-Host "`n--- Orchestrator 最近错误日志 ---" -ForegroundColor DarkYellow
        Get-Content $OrchErrLog -Tail 15
    }
    if (Test-Path $McpErrLog) {
        Write-Host "`n--- FastMCP 最近错误日志 ---" -ForegroundColor DarkYellow
        Get-Content $McpErrLog -Tail 15
    }
    exit 1
}

Write-Host "`n============================================================" -ForegroundColor Green
Write-Host "  服务已全部就绪并运行正常！" -ForegroundColor Green
Write-Host "  - Web 控制台 : http://127.0.0.1:8000" -ForegroundColor White
Write-Host "  - 健康检查   : http://127.0.0.1:8000/health" -ForegroundColor White
Write-Host "  - FastMCP SSE: http://127.0.0.1:8001/sse" -ForegroundColor White
Write-Host "  - 日志目录   : $LogDir" -ForegroundColor Gray
Write-Host "============================================================" -ForegroundColor Green

if (-not $NoBrowser) {
    $launchUrl = "http://127.0.0.1:8000/?t=$(Get-Date -Format 'yyyyMMddHHmmss')"
    Write-Host "`n正在打开系统默认浏览器访问 $launchUrl ..." -ForegroundColor Cyan
    Start-Process $launchUrl
}

if (-not $NoPause) {
    Write-Host "`n[运行中] 请保持本窗口开启；按任意键可优雅停止所有服务并退出。" -ForegroundColor Yellow
    Write-Host "（如需在其他窗口手动停止，也可随时双击「一键停止.bat」）" -ForegroundColor DarkGray
    try {
        [void][System.Console]::ReadKey($true)
    } catch {
        Read-Host "按 Enter 键停止所有服务"
    }
    Write-Host "`n正在关闭 ScholarDefense 全部服务..." -ForegroundColor Yellow
    & $StopScript -NoPause
}
