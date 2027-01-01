@echo off
echo ============================================================
echo   SBA CSV-to-XML Tool - Setup
echo ============================================================
echo.

REM Check if Python is installed
python --version >nul 2>&1
if errorlevel 1 (
    echo ERROR: Python is not installed.
    echo.
    echo Please download Python from https://www.python.org/downloads/
    echo IMPORTANT: Check "Add Python to PATH" during installation.
    echo.
    pause
    exit /b 1
)

echo Installing required packages...
REM As CI installs them: only the exact files pinned by hash in requirements.txt,
REM and only wheels, so no package's setup.py runs. "python -m pip" installs for
REM the python that run.bat starts; %~dp0 is this folder, which is not the
REM current one when this is run as Administrator.
python -m pip install --only-binary :all: --require-hashes -r "%~dp0requirements.txt"
echo.

if errorlevel 1 (
    echo ERROR: Failed to install packages.
    echo Try running this as Administrator.
    pause
    exit /b 1
)

echo ============================================================
echo   Setup complete! You can now run the tool.
echo.
echo   To start: double-click "run.bat"
echo   Or type:  python run.py
echo ============================================================
echo.
pause
