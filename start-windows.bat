@echo off
REM Transit Visualizer launcher (Windows) - Windows-ready scaffold.
setlocal
cd /d "%~dp0"

REM read port from config.json
for /f "usebackq tokens=*" %%i in (`python -c "import json;c=json.load(open('config.json'));print(c['server']['port'])"`) do set PORT=%%i
if "%PORT%"=="" set PORT=8770
set URL=http://127.0.0.1:%PORT%/

REM start proxy (pythonw = no console window)
start "" pythonw server.py
REM give it a moment
ping -n 3 127.0.0.1 >nul

REM open as a frameless app window via Chrome/Edge if present
set CHROME="C:\Program Files\Google\Chrome\Application\chrome.exe"
set EDGE="C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
if exist %CHROME% (
  start "" %CHROME% --app=%URL% --window-size=440,600 --window-position=1000,30 --user-data-dir="%~dp0.chrome-profile"
) else if exist %EDGE% (
  start "" %EDGE% --app=%URL% --window-size=440,600 --window-position=1000,30 --user-data-dir="%~dp0.edge-profile"
) else (
  start "" %URL%
)
endlocal
