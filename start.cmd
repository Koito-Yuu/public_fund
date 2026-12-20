@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
title FundScope - 一键启动

set "PYTHONUTF8=1"
set "PORT=8765"

echo ============================================
echo   FundScope 公募基金持仓分析看板 · 一键启动
echo ============================================
echo.

rem ---------- 1. 查找 Python ----------
set "PY="
where python >nul 2>nul && set "PY=python"
if not defined PY (
  where py >nul 2>nul && set "PY=py -3"
)
if not defined PY goto :no_python

%PY% -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if errorlevel 1 goto :old_python

rem ---------- 2. 检查依赖 ----------
%PY% -c "import flask, waitress, akshare, pandas, numpy, requests, lxml, bs4" >nul 2>nul
if not errorlevel 1 goto :deps_ok
echo [提示] 检测到依赖缺失，正在安装 requirements.txt ...
%PY% -m pip install -r requirements.txt
if errorlevel 1 goto :pip_failed
echo.

:deps_ok
rem ---------- 3. 选择端口 ----------
rem 8765 被占用时：如果是 FundScope 直接打开浏览器，否则自动换空闲端口
%PY% -c "import socket,sys; s=socket.socket(); s.settimeout(0.3); r=s.connect_ex(('127.0.0.1',8765)); s.close(); sys.exit(0 if r==0 else 1)"
if errorlevel 1 goto :launch

%PY% -c "import json,urllib.request as u; d=json.load(u.urlopen('http://127.0.0.1:8765/api/health',timeout=2)); raise SystemExit(0 if d.get('ok') is True else 1)" >nul 2>nul
if errorlevel 1 goto :pick_port
echo FundScope 已在运行: http://127.0.0.1:8765/
start "" "http://127.0.0.1:8765/"
timeout /t 2 /nobreak >nul
exit /b 0

:pick_port
echo [提示] 端口 8765 被其他程序占用，正在自动选择空闲端口...
%PY% -c "import socket; print(next((p for p in range(8766, 8800) if socket.socket().connect_ex(('127.0.0.1', p)) != 0), 0))" > "%TEMP%\fundscope_port.txt"
set /p PORT=<"%TEMP%\fundscope_port.txt"
del "%TEMP%\fundscope_port.txt" >nul 2>nul
if "%PORT%"=="0" goto :no_port
if "%PORT%"=="" goto :no_port

:launch
if not exist "data\fund.db" (
  echo [提示] 尚未预热本地数据，首次打开页面会较慢。
  echo        可另开窗口运行 python scripts\warmup.py 预热后再启动。
  echo.
)
echo 启动地址: http://127.0.0.1:%PORT%/
echo 关闭本窗口或按 Ctrl+C 可停止服务。
echo.
start "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 3; Start-Process 'http://127.0.0.1:%PORT%/'"
%PY% app.py --port %PORT%
echo.
echo FundScope 已停止。
pause
exit /b 0

:no_python
echo [错误] 未找到 Python。请先安装 Python 3.10 或以上版本，并勾选 Add python.exe to PATH。
pause
exit /b 1

:old_python
echo [错误] 当前 Python 版本低于 3.10，请升级后重试。
%PY% --version
pause
exit /b 1

:pip_failed
echo [错误] 依赖安装失败，请检查网络后重试，或手动执行: pip install -r requirements.txt
pause
exit /b 1

:no_port
echo [错误] 8765-8799 端口均被占用，请释放端口后重试。
pause
exit /b 1
