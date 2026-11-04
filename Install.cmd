@echo off
setlocal
set "FANSUB_BOOTSTRAP=%LOCALAPPDATA%\Kiterow\Fansub Automatons\python-3.13.7"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONUTF8=1"
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0bootstrap.ps1"
if errorlevel 1 exit /b 1
if "%~1"=="--bootstrap-only" exit /b 0
"%FANSUB_BOOTSTRAP%\tools\python.exe" -B "%~dp0install.py" %*
exit /b %ERRORLEVEL%
