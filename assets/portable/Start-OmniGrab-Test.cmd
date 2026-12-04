@echo off
if not exist "%~dp0OmniGrab.exe" (
    echo Extract the complete OmniGrab folder before running this launcher.
    pause
    exit /b 1
)
start "" "%~dp0OmniGrab.exe" --test-profile
