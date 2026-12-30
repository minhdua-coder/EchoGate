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
rem .venv khong doc pip.ini nam canh Python goc, noi may cong ty hay khai bao kho noi bo.
if exist .venv\pip.ini goto install_packages
"%VENV_PY%" -c "import os, shutil, sys; p = os.path.join(sys.base_prefix, 'pip.ini'); os.path.exists(p) and shutil.copyfile(p, os.path.join(sys.prefix, 'pip.ini'))"

:install_packages
echo [2/4] Kiem tra va cai thu vien con thieu
rem Chi cai thu vien, khong dong goi EchoGate: run.bat chay thang tu src nen khong can hatchling.
"%VENV_PY%" -c "import tomllib; print(*tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies'], sep='\n')" > .venv\requirements.txt
if errorlevel 1 goto failed
"%VENV_PY%" -m pip install --disable-pip-version-check -r .venv\requirements.txt
if errorlevel 1 goto install_failed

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

:install_failed
echo.
echo [LOI] pip khong cai duoc thu vien. Dang hoi thu kho thu vien de tim ly do...
"%VENV_PY%" -m pip download -vv --no-input --retries 0 --timeout 10 --no-deps --disable-pip-version-check -d .venv\pip-test fastapi > .venv\pip-test.log 2>&1
if errorlevel 1 goto index_failed
echo       Van tai duoc fastapi, vay loi nam o thu vien neu ten o tren.
goto failed

:index_failed
findstr /C:"Looking in" /C:"Fetched page" /C:"Could not fetch URL" /C:"Ignoring indexes" /C:"connection broken" .venv\pip-test.log
echo.
echo       pip khong lay duoc goi nao tu kho thu vien, ke ca fastapi.
echo       - 401: kho can dang nhap, tai khoan thieu hoac sai. 403 hoac 407: bi tu choi hoac bi chan. 404: kho khong co goi nay.
echo       - Co dong "Fetched page": nhan duoc trang web nhung khong co goi, thuong la trang chan.
echo       - May cong ty thuong phai dung kho noi bo. Hoi IT dia chi kho PyPI noi bo, roi chay:
echo           .venv\Scripts\python -m pip config --site set global.index-url DIA_CHI_KHO
echo         sau do chay lai setup.bat.
echo       Chi tiet nam trong .venv\pip-test.log

:failed
echo.
echo [LOI] Cai dat chua xong, xem thong bao o tren.
pause
exit /b 1
