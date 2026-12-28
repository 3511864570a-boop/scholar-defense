@echo off
chcp 65001 >nul
cd /d "%~dp0"
title ScholarDefense Pipeline - 一键停止服务

echo ============================================================
echo   正在停止 ScholarDefense Pipeline (端口 8000 / 8001)
echo ============================================================

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop_dev.ps1" %*

echo.
if /I not "%~1"=="-NoPause" pause
exit /b 0
