@echo off
chcp 65001 >nul
cd /d "%~dp0"

for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":8899 " ^| findstr "LISTENING"') do (
    echo [hip-console] 正在停止后台进程 PID: %%a ...
    taskkill /F /PID %%a >nul 2>&1
)

echo [hip-console] 已停止。
pause
