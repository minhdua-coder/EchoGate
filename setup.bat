@echo off
rem Tao moi truong ao .venv, kiem tra va cai cac thu vien EchoGate can.
rem Chay lai bao nhieu lan cung duoc: thu vien da du thi giu nguyen.
rem Noi dung viet khong dau de hien dung tren moi bang ma cua cmd.
setlocal
cd /d "%~dp0"
set "VENV_PY=.venv\Scripts\python.exe"
set "CHECK_VERSION=import sys; sys.exit(sys.version_info < (3, 11))"

echo [1/4] Kiem tra moi truong ao .venv
"%VENV_PY%" -c "%CHECK_VERSION%" >nul 2>&1
if not errorlevel 1 goto venv_ready

set "PYTHON="
py -3 -c "%CHECK_VERSION%" >nul 2>&1
if not errorlevel 1 set "PYTHON=py -3"
if defined PYTHON goto create_venv
python -c "%CHECK_VERSION%" >nul 2>&1
if not errorlevel 1 set "PYTHON=python"
if defined PYTHON goto create_venv
echo [LOI] Khong tim thay Python 3.11 tro len.
echo       Tai tai https://www.python.org/downloads/ va chon "Add python.exe to PATH".
goto failed

:create_venv
echo       Chua co hoac khong dung duoc, dang tao moi...
%PYTHON% -m venv --clear .venv
if errorlevel 1 goto failed

:venv_ready
"%VENV_PY%" --version

rem .venv do uv tao khong co san pip.
"%VENV_PY%" -m pip --version >nul 2>&1
if not errorlevel 1 goto install
"%VENV_PY%" -m ensurepip
if errorlevel 1 goto failed

:install
echo [2/4] Kiem tra va cai thu vien con thieu
"%VENV_PY%" -m pip install --disable-pip-version-check -e .
if errorlevel 1 goto failed

echo [3/4] Kiem tra xung dot giua cac thu vien
"%VENV_PY%" -m pip check
if errorlevel 1 goto failed

echo [4/4] Kiem tra file cau hinh
if exist echogate.toml goto done
copy echogate.example.toml echogate.toml >nul
if errorlevel 1 goto failed
echo       Da tao echogate.toml tu file mau.

:done
echo.
echo Cai dat xong. Sua echogate.toml neu can, roi chay run.bat.
pause
exit /b 0

:failed
echo.
echo [LOI] Cai dat chua xong, xem thong bao o tren.
pause
exit /b 1
