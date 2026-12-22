@echo off
setlocal
set "ROOT=%~dp0..\.."
set "ELECTRON=%ROOT%\node_modules\electron\dist\electron.exe"
if not exist "%ELECTRON%" (
  echo [CortexWatch] Electron binary not found at %ELECTRON%
  exit /b 1
)
if "%CORTEX_WATCH_HUB_URL%"=="" set "CORTEX_WATCH_HUB_URL=http://127.0.0.1:18765"
if "%CORTEX_WATCH_FALLBACK_URL%"=="" set "CORTEX_WATCH_FALLBACK_URL=http://127.0.0.1:8765"
start "" "%ELECTRON%" "%~dp0"
