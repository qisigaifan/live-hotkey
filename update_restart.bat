@echo off
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\update_restart.ps1"
echo.
echo 完成。如果没有自动打开直播助手，请从微信里重新打开。
pause
