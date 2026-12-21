@echo off
setlocal
cd /d "%~dp0"
curl.exe -fsS --max-time 3 http://127.0.0.1:8000/docs >nul 2>nul
if errorlevel 1 start "VUZ CRM - API" /D "%~dp0backend" cmd.exe /k "..\.venv\Scripts\python.exe -X utf8 run.py"
curl.exe -fsS --max-time 5 http://127.0.0.1:3000/login >nul 2>nul
if errorlevel 1 start "VUZ CRM - Web" /D "%~dp0frontend" cmd.exe /k "node node_modules/next/dist/bin/next dev -H 127.0.0.1 -p 3000"
echo Starting VUZ CRM...
for /L %%i in (1,1,30) do (
  curl.exe -fsS --max-time 3 http://127.0.0.1:8000/docs >nul 2>nul && curl.exe -fsS --max-time 5 http://127.0.0.1:3000/login >nul 2>nul && goto ready
  timeout /t 1 /nobreak >nul
)
echo Check API and Web windows for errors.
pause
exit /b 1
:ready
if /i "%~1"=="--no-open" exit /b 0
start "" "http://127.0.0.1:3000/"
