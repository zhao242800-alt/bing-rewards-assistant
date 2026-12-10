@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PY_EXE=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if exist "%PY_EXE%" (
    "%PY_EXE%" -s "%~dp0app.py" %*
) else (
    py -3.13 -s "%~dp0app.py" %*
)
if errorlevel 1 (
    echo.
    echo [错误] 程序异常退出，请查看上方日志或 logs\bing_rewards.log
    pause
)
