@echo off
REM ===================================================================
REM  RegMiner launcher for Windows.
REM
REM  Double-click this file. On the first run it creates a virtual
REM  environment and installs the Python packages; after that it just
REM  starts the app.
REM
REM  You still need Tesseract OCR installed once, separately:
REM      winget install UB-Mannheim.TesseractOCR
REM  See WINDOWS.md for the full walkthrough.
REM ===================================================================

setlocal

REM Work from this script's own folder, so double-clicking works no matter
REM what the shell's current directory happens to be.
cd /d "%~dp0"

set "VENV_PY=.venv\Scripts\python.exe"

if exist "%VENV_PY%" goto :launch


REM ---- First run: build the virtual environment -----------------------
REM Note: this is written with labels rather than one big parenthesized
REM if-block on purpose. cmd.exe expands %VARIABLES% when it parses a whole
REM block, so a variable set inside a block reads back as empty later in
REM that same block.

echo First run detected - setting up the virtual environment...
echo.

REM Prefer the py launcher; fall back to plain python on PATH.
set "BOOTSTRAP_PY="
where py >nul 2>nul && set "BOOTSTRAP_PY=py -3"
if defined BOOTSTRAP_PY goto :have_python
where python >nul 2>nul && set "BOOTSTRAP_PY=python"
if defined BOOTSTRAP_PY goto :have_python
goto :no_python

:have_python
%BOOTSTRAP_PY% -m venv .venv
if errorlevel 1 goto :venv_failed
if not exist "%VENV_PY%" goto :venv_failed

echo Installing dependencies...
"%VENV_PY%" -m pip install --upgrade pip
"%VENV_PY%" -m pip install -r requirements.txt
if errorlevel 1 goto :pip_failed

echo.
echo Setup complete.
echo.


REM ---- Launch the app ------------------------------------------------
:launch
REM Deliberately python.exe and not pythonw.exe: the console window is where
REM an import-time traceback actually becomes visible, and pythonw leaves the
REM spawned OCR worker processes with no stdout. The GUI has its own status
REM log, so this console is purely a safety net -- ignore it in normal use.
"%VENV_PY%" winminer.py
if errorlevel 1 goto :app_failed
goto :eof


REM ---- Failure paths --------------------------------------------------
:no_python
echo ERROR: Python does not appear to be installed.
echo.
echo Install Python 3.13 ^(64-bit^) from https://www.python.org/downloads/
echo and be sure to check "Add python.exe to PATH" in the installer.
echo.
pause
exit /b 1

:venv_failed
echo.
echo ERROR: could not create the virtual environment in .venv
echo.
echo If a broken .venv folder already exists, delete it and run this again.
echo.
pause
exit /b 1

:pip_failed
echo.
echo ERROR: dependency installation failed.
echo.
echo See the "Troubleshooting" section of WINDOWS.md - the usual cause is a
echo Python version with no PyMuPDF wheel published yet. Installing Python
echo 3.13, deleting the .venv folder, and re-running this script fixes it.
echo.
pause
exit /b 1

:app_failed
echo.
echo RegMiner exited with an error. The message above is the useful part.
echo.
pause
exit /b 1
