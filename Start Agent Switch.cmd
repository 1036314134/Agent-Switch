@echo off
cd /d "%~dp0"
for /f "tokens=1,3" %%A in (agent_switch\__init__.py) do (
    if "%%A"=="__version__" if exist "dist\Agent Switch %%~B\Agent Switch.exe" (
        start "" "dist\Agent Switch %%~B\Agent Switch.exe"
        exit /b 0
    )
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
