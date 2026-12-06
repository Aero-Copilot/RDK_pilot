@echo off
REM ???????????
setlocal
cd /d "%~dp0"

REM ?? venv (?? asr_backend ?????)
set "PY="
if exist "..\asr-venv\Scripts\python.exe" set "PY=..\asr-venv\Scripts\python.exe"
if exist "asr-venv\Scripts\python.exe"   set "PY=asr-venv\Scripts\python.exe"

if "%PY%"=="" (
    echo [ERROR] ??? asr-venv\Scripts\python.exe
    echo ??????:
    echo   ASRBackend\
    echo     asr_backend\  <- ??
    echo     asr-venv\
    pause & exit /b 1
)

echo [ASR] Starting on :8899  (Ctrl+C to stop)
"%PY%" app.py
endlocal
