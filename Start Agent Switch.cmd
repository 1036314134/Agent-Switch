@echo off
cd /d "%~dp0"
if exist "dist\Agent Switch 0.8.11\Agent Switch.exe" (
    start "" "dist\Agent Switch 0.8.11\Agent Switch.exe"
    exit /b 0
)
if exist "dist\Agent Switch\Agent Switch.exe" (
    start "" "dist\Agent Switch\Agent Switch.exe"
    exit /b 0
)
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" -m agent_switch
    exit /b 0
)
echo Desktop bundle or project .venv not found. See README.md for setup.
pause
exit /b 1
