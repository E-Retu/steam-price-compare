@echo off
setlocal
cd /d "%~dp0"
title  DISABLE  Steam hover price comparison

echo ============================================================
echo   DISABLE Steam ^<-^> Instant-Gaming hover comparison
echo ============================================================
echo.
echo This turns the debugging hook back OFF and restarts Steam,
echo removing the security exposure. The comparison tool will no
echo longer be able to read hovered games until you enable again.
echo.
echo Close this window now to cancel, or...
pause
echo.
echo Working... (Steam will close and reopen)

set "PY=python"
where python >nul 2>nul || set "PY=py"
if exist "Steam Price Compare.exe" (
    start "" /wait "Steam Price Compare.exe" --disable
) else (
    "%PY%" setup_steam.py disable
)
if errorlevel 1 (
    echo.
    echo Something went wrong. Details are in:
    echo   %LOCALAPPDATA%\SteamPriceCompare\app.log
    echo You can also delete the file .cef-enable-remote-debugging
    echo from your Steam folder yourself, then restart Steam.
) else (
    echo.
    echo Debugging hook is OFF.
)
echo.
pause
