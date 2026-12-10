@echo off
chcp 65001 >nul
cd /d "%~dp0"

netstat -ano | findstr ":8899 " | findstr "LISTENING" >nul 2>&1
if %errorlevel%==0 (
    echo [hip-console] 端口 8899 已在运行中: http://127.0.0.1:8899
    pause
    exit /b 0
)

powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath 'python' -ArgumentList '-u','server.py','--port','8899','--host','0.0.0.0' -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput '%~dp0run.log' -RedirectStandardError '%~dp0err.log'"

timeout /t 2 /nobreak >nul
netstat -ano | findstr ":8899 " | findstr "LISTENING" >nul 2>&1
if %errorlevel%==0 (
    echo [hip-console] 已在后台启动: http://127.0.0.1:8899
    echo [hip-console] 日志文件: run.log / err.log
) else (
    echo [hip-console] 启动可能失败，请查看 err.log
)
pause
