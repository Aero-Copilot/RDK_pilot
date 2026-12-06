@echo off
setlocal

set "ROOT=%~dp0"
for %%P in ("%ROOT%..") do set "REPO=%%~fP"

set "PY=%REPO%\asr-venv\Scripts\python.exe"
set "PI=%REPO%\asr-venv\Scripts\pyinstaller.exe"
set "PIP=%REPO%\asr-venv\Scripts\pip.exe"

if not exist "%PY%" (
    echo [ERROR] No venv at %PY%
    echo Create: python -m venv "%REPO%\asr-venv"
    pause & exit /b 1
)

if not exist "%PI%" (
    echo [INFO] Installing PyInstaller ...
    "%PIP%" install pyinstaller || pause & exit /b 1
)

echo [INFO] Cleaning old build/dist ...
if exist "%ROOT%build" rmdir /s /q "%ROOT%build"
if exist "%ROOT%dist"  rmdir /s /q "%ROOT%dist"

echo [INFO] Building ...
pushd "%ROOT%"
"%PI%" asr.spec --noconfirm --clean
set "RC=%ERRORLEVEL%"
popd

if %RC% neq 0 (
    echo [ERROR] PyInstaller failed with code %RC%
    pause & exit /b %RC%
)

if not exist "%ROOT%dist\ASRBackend\ASRBackend.exe" (
    echo [ERROR] ASRBackend.exe not found
    pause & exit /b 1
)

echo.
echo === DONE ===
echo Output: %ROOT%dist\ASRBackend
echo Start : cd dist\ASRBackend ^& ASRBackend.exe
echo Health: http://localhost:8899/health
echo Model downloads once to %USERPROFILE%\.cache\modelscope
pause
endlocal
