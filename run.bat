@echo off
rem Chay EchoGate bang moi truong ao .venv do setup.bat tao.
rem Tham so duoc chuyen tiep, vi du: run.bat -c khac.toml
setlocal
cd /d "%~dp0"
set "VENV_PY=.venv\Scripts\python.exe"
rem De chu tieng Viet khong bi loi khi ghi ra file, vi du: run.bat > log.txt
set "PYTHONUTF8=1"
set "PYTHONPATH=%CD%\src"

if exist "%VENV_PY%" goto start
echo [LOI] Chua co moi truong ao .venv. Hay chay setup.bat truoc.
pause
exit /b 1

:start
echo Dang chay EchoGate. Nhan Ctrl+C de dung.
"%VENV_PY%" -m echogate %*
if not errorlevel 1 exit /b 0
echo.
echo [LOI] EchoGate dung vi loi o tren. Neu thieu thu vien hoac file cau hinh, hay chay lai setup.bat.
pause
exit /b 1
