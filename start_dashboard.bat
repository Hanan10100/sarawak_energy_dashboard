@echo off
rem Starts the local server for the Sarawak Energy Dashboard and opens it in your browser.
cd /d "%~dp0"
set "PY=C:\Program Files\QGIS 3.44.7\apps\Python312\python.exe"
if not exist "%PY%" set "PY=python"
echo Starting dashboard server... (close this window or press Ctrl+C to stop)
"%PY%" -I tools\serve.py 8000
pause
