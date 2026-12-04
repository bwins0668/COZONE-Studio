@echo off
if not exist "%~dp0COZONE.exe" (
    echo Extract the complete COZONE folder before running this launcher.
    pause
    exit /b 1
)
start "" "%~dp0COZONE.exe" --test-profile
