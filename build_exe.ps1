# ScholarDefense Pipeline 绿色便携 EXE 打包脚本 (PyInstaller --onedir)
# 生成目录: dist\ScholarDefense\ScholarDefense.exe

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PyInstallerExe = Join-Path $ProjectRoot ".venv\Scripts\pyinstaller.exe"
$DistDir = Join-Path $ProjectRoot "dist\ScholarDefense"

if (-not (Test-Path $PyInstallerExe)) {
    Write-Error "未找到 $PyInstallerExe，请先在 .venv 中安装 pyinstaller"
}

Set-Location -LiteralPath $ProjectRoot

Write-Host "[1/3] 清理旧的 build / dist 产物..." -ForegroundColor Yellow
Remove-Item -Recurse -Force (Join-Path $ProjectRoot "build"), $DistDir -ErrorAction SilentlyContinue

Write-Host "[2/3] 调用 PyInstaller 打包 ScholarDefense.exe..." -ForegroundColor Cyan
& $PyInstallerExe `
    --noconfirm `
    --clean `
    --onedir `
    --console `
    --name "ScholarDefense" `
    --collect-all "fastmcp" `
    --collect-all "mcp" `
    --collect-all "pptx" `
    --collect-submodules "uvicorn" `
    --collect-submodules "fastapi" `
    --collect-submodules "starlette" `
    --collect-submodules "pydantic" `
    --collect-submodules "pydantic_settings" `
    --collect-submodules "sse_starlette" `
    --collect-submodules "httpx" `
    --collect-submodules "orchestrator" `
    --collect-submodules "mcp_wrappers" `
    --hidden-import "PIL.Image" `
    --hidden-import "pypdf" `
    --exclude-module "torch" `
    --exclude-module "torchvision" `
    --exclude-module "transformers" `
    --exclude-module "docling" `
    --exclude-module "docling_core" `
    --exclude-module "docling_parse" `
    --exclude-module "docling_ibm_models" `
    --exclude-module "cv2" `
    --exclude-module "scipy" `
    --exclude-module "pandas" `
    --exclude-module "numpy" `
    --exclude-module "matplotlib" `
    --exclude-module "pytest" `
    --exclude-module "faker" `
    --exclude-module "tree_sitter" `
    --exclude-module "rapidocr" `
    --exclude-module "openpyxl" `
    --exclude-module "sympy" `
    --exclude-module "accelerate" `
    --exclude-module "huggingface_hub" `
    launcher.py

if ($LASTEXITCODE -ne 0) {
    Write-Error "PyInstaller 打包失败，退出码: $LASTEXITCODE"
}

Write-Host "[3/3] 同步前端、模板、演示论文及预热 SHA-256 缓存至发布目录（严禁拷贝私密 .env）..." -ForegroundColor Cyan
foreach ($dirName in @("frontend", "templates")) {
    Copy-Item -Path (Join-Path $ProjectRoot $dirName) -Destination (Join-Path $DistDir $dirName) -Recurse -Force
}

$TargetShaCache = Join-Path $DistDir "assets_cache\sha256_cache"
New-Item -ItemType Directory -Force -Path $TargetShaCache | Out-Null
$SourceShaCache = Join-Path $ProjectRoot "assets_cache\sha256_cache"
if (Test-Path $SourceShaCache) {
    Copy-Item -Path (Join-Path $SourceShaCache "*") -Destination $TargetShaCache -Recurse -Force
}

foreach ($fileName in @(".env.example", "sample_paper.pdf", "sample_paper_2.pdf", "AGENTS.md", "使用说明.md")) {
    $srcFile = Join-Path $ProjectRoot $fileName
    if (Test-Path $srcFile) {
        Copy-Item -Path $srcFile -Destination (Join-Path $DistDir $fileName) -Force
    }
}

Write-Host "`n[完成] 绿色便携版已生成至: $DistDir" -ForegroundColor Green
Write-Host "  - 可执行文件: $(Join-Path $DistDir 'ScholarDefense.exe')" -ForegroundColor White
