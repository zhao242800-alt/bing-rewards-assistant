@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist "%~dp0logs" mkdir "%~dp0logs" >nul 2>&1
set "BAT_LOG=%~dp0logs\launcher_bat.log"
echo [%date% %time%] === BAT Launcher Start ===>> "%BAT_LOG%"
echo [%date% %time%] WorkDir=%~dp0>> "%BAT_LOG%"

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
    echo [%date% %time%] Using py.exe -3>> "%BAT_LOG%"
    echo [启动] 使用系统 py -3 启动助手...
    py -3 -s "%~dp0app.py" %*
    goto :check_err
)

where python.exe >nul 2>&1
if not errorlevel 1 (
    echo [%date% %time%] Using python.exe from PATH>> "%BAT_LOG%"
    echo [启动] 使用 PATH 中的 python.exe 启动助手...
    python -s "%~dp0app.py" %*
    goto :check_err
)

echo [%date% %time%] ERROR: No Python found>> "%BAT_LOG%"
echo [错误] 未找到内置 Python 运行时（runtime\python\python.exe），且系统未安装 Python。
echo 请确认完整解压项目包，或前往 https://www.python.org/ 安装 Python 3.13。
pause
exit /b 1

:run_py
echo [%date% %time%] Using PY_EXE=%PY_EXE%>> "%BAT_LOG%"
echo [启动] Python: "%PY_EXE%"
"%PY_EXE%" -s "%~dp0app.py" %*

:check_err
set "EXIT_CODE=%ERRORLEVEL%"
(echo [%date% %time%] ExitCode=%EXIT_CODE%) >> "%BAT_LOG%"
if not "%EXIT_CODE%"=="0" (
    echo.
    echo [错误] 程序异常退出 ^(ExitCode=%EXIT_CODE%^)，请查看上方输出或 logs\startup_error.log / logs\bing_rewards.log
    pause
)
