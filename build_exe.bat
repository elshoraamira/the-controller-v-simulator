@echo off
cd /d "%~dp0"

if not exist "MAK.ico" (
  echo MAK.ico not found in this folder.
  exit /b 1
)

echo Building one-file V-Simulator.exe ...
python -m PyInstaller --noconfirm --clean V-Simulator.spec
if errorlevel 1 exit /b 1

echo.
echo Done: dist\V-Simulator.exe
explorer dist
