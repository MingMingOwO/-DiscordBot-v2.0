@echo off
chcp 65001 >nul
setlocal EnableExtensions
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
set "VENV_PY=%ROOT%\venv\Scripts\python.exe"

if /i "%~1"=="--run-bot" goto :run_bot
if /i "%~1"=="--run-web" goto :run_web

title Discord Bot Dashboard v2.0 - Launcher
cd /d "%ROOT%"

echo ========================================================
echo   Discord Bot Dashboard v2.0 - Quick Launcher
echo ========================================================
echo.

if not exist "%ROOT%\main.py" goto :err_missing_files
if not exist "%ROOT%\web_admin.py" goto :err_missing_files

if exist "%ROOT%\.env" goto :check_venv
echo [ERROR] .env file not found!
if exist "%ROOT%\.env.example" (
    echo Please copy .env.example to .env and fill in your API keys.
) else (
    echo Please create .env with DISCORD_TOKEN and GEMINI_API_KEY.
)
echo.
pause
exit /b 1

:check_venv
if not exist "%VENV_PY%" goto :find_python
"%VENV_PY%" -c "import sys" >nul 2>&1
if not errorlevel 1 goto :check_deps
echo [WARN] Existing venv is invalid or copied from another PC. Rebuilding...
rmdir /s /q "%ROOT%\venv"

:find_python
echo [INFO] Searching for installed Python...
set "SYS_PY="
py -3.12 -c "import sys" >nul 2>&1
if not errorlevel 1 set "SYS_PY=py -3.12"
if defined SYS_PY goto :create_venv
py -3 -c "import sys" >nul 2>&1
if not errorlevel 1 set "SYS_PY=py -3"
if defined SYS_PY goto :create_venv
python -c "import sys" >nul 2>&1
if not errorlevel 1 set "SYS_PY=python"
if not defined SYS_PY goto :err_no_python

:create_venv
echo [INFO] Creating virtual environment using: %SYS_PY%
%SYS_PY% -m venv "%ROOT%\venv"
if errorlevel 1 goto :err_venv_fail

:check_deps
"%VENV_PY%" -c "import discord, aiosqlite, dotenv, fastapi, uvicorn, jinja2, itsdangerous, aiohttp, importlib.util, sys; from google import genai; sys.exit(0 if (importlib.util.find_spec('python_multipart') or importlib.util.find_spec('multipart')) else 1)" >nul 2>&1
if not errorlevel 1 goto :launch_all

echo [INFO] Installing required Python packages...
"%VENV_PY%" -m pip install --upgrade pip
if exist "%ROOT%\requirements.txt" (
    "%VENV_PY%" -m pip install -r "%ROOT%\requirements.txt"
) else (
    "%VENV_PY%" -m pip install discord.py google-genai aiosqlite python-dotenv fastapi uvicorn python-multipart jinja2 itsdangerous aiohttp
)
if errorlevel 1 goto :err_pip_fail

:launch_all
echo [1/3] Starting Discord Bot (main.py)...
start "Discord Bot - main.py" /D "%ROOT%" cmd /k call "%~f0" --run-bot

echo [2/3] Starting Web Admin (web_admin.py)...
start "Web Admin - web_admin.py" /D "%ROOT%" cmd /k call "%~f0" --run-web

echo [3/3] Waiting 3 seconds, then opening browser...
timeout /t 3 /nobreak >nul
start "" "http://127.0.0.1:8000"

echo.
echo [OK] Started successfully!
echo      Dashboard URL : http://127.0.0.1:8000
echo      To stop       : Close the two popped-up CMD windows (or press Ctrl+C).
echo      Note          : Do not run main.py on two computers at the same time.
echo.
timeout /t 5 >nul
exit /b 0

:run_bot
title Discord Bot (main.py)
cd /d "%ROOT%"
echo [RUNNING] Discord Bot (main.py) - Press Ctrl+C to stop
echo.
"%VENV_PY%" main.py
echo.
echo [STOPPED] main.py exited with code %ERRORLEVEL%.
pause
exit /b %ERRORLEVEL%

:run_web
title Web Admin (web_admin.py)
cd /d "%ROOT%"
echo [RUNNING] Web Admin (web_admin.py) - http://127.0.0.1:8000
echo [TIP] Always open http://127.0.0.1:8000 (not localhost) for OAuth2 login.
echo.
"%VENV_PY%" web_admin.py
echo.
echo [STOPPED] web_admin.py exited with code %ERRORLEVEL%.
pause
exit /b %ERRORLEVEL%

:err_missing_files
echo [ERROR] main.py or web_admin.py not found in:
echo         %ROOT%
echo Please place start.bat in the same folder as main.py and web_admin.py.
echo.
pause
exit /b 1

:err_no_python
echo [ERROR] Working Python was not found on this PC.
echo Please install Python 3.12 (check "Add python.exe to PATH"), or run:
echo     winget install -e --id Python.Python.3.12
echo If Microsoft Store pops up, disable python.exe in App execution aliases.
echo.
pause
exit /b 1

:err_venv_fail
echo [ERROR] Failed to create virtual environment (venv).
echo.
pause
exit /b 1

:err_pip_fail
echo [ERROR] Failed to install required packages. Check your internet connection.
echo.
pause
exit /b 1
