@echo off
chcp 65001 >nul
cd /d "%~dp0"
title ScholarDefense Pipeline - 一键启动控制台

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_dev.ps1" %*
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [错误] 启动过程中发生异常，退出码: %EXIT_CODE%
    echo 请检查上方日志信息或查看 logs 目录中的错误日志。
    echo %* | findstr /I "NoPause" >nul || pause
)
exit /b %EXIT_CODE%
