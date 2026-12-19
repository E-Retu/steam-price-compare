@echo off
setlocal
cd /d "%~dp0"

REM Advanced / developer launch: runs the Python source directly instead of the
REM packaged .exe. Requires Python 3 installed. Most people should just use
REM "Steam Price Compare.exe" -- no install needed.

set "PYW=pythonw"
where pythonw >nul 2>nul || set "PYW=pyw"

start "" "%PYW%" app.py
