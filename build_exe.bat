@echo off
cd /d "%~dp0"

echo Creating icon from MAK.png...
python -c "from PIL import Image; Image.open('MAK.png').convert('RGBA').save('MAK.ico', format='ICO', sizes=[(16,16),(32,32),(48,48),(64,64),(128,128),(256,256)])"
if errorlevel 1 (
  echo Install Pillow first: pip install pillow
  exit /b 1
)

echo Building one-file V-Simulator.exe ...
python -m PyInstaller --noconfirm --clean V-Simulator.spec
if errorlevel 1 exit /b 1

echo.
echo Done: dist\V-Simulator.exe
explorer dist
