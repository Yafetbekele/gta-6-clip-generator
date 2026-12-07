@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
 echo Python environment is missing. Run setup-android.ps1 first.
 pause
 exit /b 1
)
".venv\Scripts\python.exe" "android_upload_menu.py"
if errorlevel 1 pause
