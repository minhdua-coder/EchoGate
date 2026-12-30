@echo off
rem Tao chung chi HTTPS cho EchoGate va cho tai khoan Windows nay tin no. Khong can quyen admin.
rem Them ten may hoac IP khac neu ung dung goi bang dia chi do, vi du: https.bat 192.168.1.5
setlocal
cd /d "%~dp0"
set "VENV_PY=.venv\Scripts\python.exe"
set "PYTHONUTF8=1"
set "PYTHONPATH=%CD%\src"

if exist "%VENV_PY%" goto library
echo [LOI] Chua co moi truong ao .venv. Hay chay setup.bat truoc.
goto failed

:library
echo [1/3] Kiem tra thu vien cryptography
"%VENV_PY%" -c "import cryptography" >nul 2>&1
if not errorlevel 1 goto create
"%VENV_PY%" -m pip install --disable-pip-version-check "cryptography>=43"
if errorlevel 1 goto failed

:create
echo [2/3] Tao chung chi trong thu muc certs
"%VENV_PY%" -m echogate.certs %*
if errorlevel 1 goto failed

echo [3/3] Them chung chi vao danh sach tin cay cua tai khoan Windows nay
echo       Neu Windows hien hop thoai hoi "EchoGate local CA", hay chon Yes.
certutil -user -addstore Root certs\echogate-ca.crt
if errorlevel 1 goto not_trusted
echo.
echo Xong.
goto next

:not_trusted
echo.
echo [CHU Y] Windows chua tin chung chi, do ban chon No hoac may cong ty chan.
echo         HTTPS van chay, nhung ung dung phai tu khai bao file certs\echogate-ca.crt.

:next
echo Neu echogate.toml chua co https_port, them dong nay vao ngay duoi dong port trong muc [server]:
echo     https_port = 8443
echo roi chay lai run.bat.
pause
exit /b 0

:failed
echo.
echo [LOI] Chua tao duoc chung chi, xem thong bao o tren. HTTP khong bi anh huong.
pause
exit /b 1
