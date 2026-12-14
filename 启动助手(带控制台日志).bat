@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "PY_EXE=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if exist "%PY_EXE%" goto :run_py

set "PY_EXE=%LOCALAPPDATA%\Programs\Python\Python314\python.exe"
if exist "%PY_EXE%" goto :run_py

set "PY_EXE=C:\Program Files\Python313\python.exe"
if exist "%PY_EXE%" goto :run_py

set "PY_EXE=C:\Program Files\Python314\python.exe"
if exist "%PY_EXE%" goto :run_py

set "PY_EXE=%~dp0runtime\python\python.exe"
if exist "%PY_EXE%" goto :run_py

where py.exe >nul 2>&1
if not errorlevel 1 (
    py -3 -s "%~dp0app.py" %*
    goto :check_err
)

where python.exe >nul 2>&1
if not errorlevel 1 (
    python -s "%~dp0app.py" %*
    goto :check_err
)

echo [错误] 未找到内置 Python 运行时（runtime\python\python.exe），且系统未安装 Python。
echo 请确认完整解压项目包，或前往 https://www.python.org/ 安装 Python 3.13。
pause
exit /b 1

:run_py
"%PY_EXE%" -s "%~dp0app.py" %*

:check_err
if errorlevel 1 (
    echo.
    echo [错误] 程序异常退出，请查看上方日志或 logs\bing_rewards.log
    pause
)

