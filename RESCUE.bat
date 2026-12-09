@echo off
title OpenPocket - BlackBox USB rescue
REM Restores an M-VAVE BlackBox from the chip's USB boot state (UBOOT, USB 4C4A:8057).
REM Windows' own mass-storage driver carries the commands. Only an administrator may send them.
REM No Zadig and no extra driver. Read-only unless --write.
REM The steps are in docs\RESCUE-WINDOWS.md.
REM   RESCUE.bat --package "C:\Users\you\Downloads\BlackBox.fwsc"
REM   RESCUE.bat --write --package "C:\Users\you\Downloads\BlackBox.fwsc"
setlocal
cd /d "%~dp0"

"%SystemRoot%\System32\fltmc.exe" >nul 2>&1
if not errorlevel 1 goto admin
echo.
echo This needs a Command Prompt opened as administrator.
echo   1. Right-click the Start button and choose "Terminal (Admin)".
echo   2. Type:  cd /d "%~dp0"
echo   3. Run RESCUE.bat again, with the same options.
echo Nothing was sent to the pedal.
echo.
if not defined RESCUE_NO_PAUSE pause
exit /b 1

:admin
set "PY="
where py >nul 2>&1 && set "PY=py -3"
if defined PY goto run
where python >nul 2>&1 && set "PY=python"
if defined PY goto run
echo.
echo Python 3 is not installed. Install it from https://www.python.org/downloads/
echo and tick "Add python.exe to PATH", then run RESCUE.bat again.
echo Nothing was sent to the pedal.
echo.
if not defined RESCUE_NO_PAUSE pause
exit /b 1

:run
%PY% tools\uboot_rescue.py %*
set "RC=%errorlevel%"
echo.
if not defined RESCUE_NO_PAUSE pause
exit /b %RC%
