param([int]$Port = 19876, [switch]$Headless, [switch]$NoBrowser)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$taskExecutable = Join-Path $PSScriptRoot 'dist\Agent Switch\Agent Switch.exe'
$taskVersionText = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'agent_switch\__init__.py') -Raw -Encoding UTF8
$taskVersion = [regex]::Match($taskVersionText, '(?m)^__version__ = "([0-9.]+)"').Groups[1].Value
$taskVersionedExecutable = Join-Path $PSScriptRoot ("dist\Agent Switch " + $taskVersion + "\Agent Switch.exe")
if ($taskVersion -and (Test-Path -LiteralPath $taskVersionedExecutable)) { $taskExecutable = $taskVersionedExecutable }
if (-not ($Headless -or $NoBrowser) -and (Test-Path -LiteralPath $taskExecutable)) {
    Start-Process -FilePath $taskExecutable -ArgumentList @('--port', "$Port") -WorkingDirectory $PSScriptRoot -WindowStyle Normal
    exit 0
}
$taskPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $taskPython)) { throw 'Create the project .venv and install requirements-desktop.txt. See README.md.' }
$taskArguments = @('-m', 'agent_switch', '--port', "$Port")
if ($Headless -or $NoBrowser) { $taskArguments += '--headless' }
& $taskPython @taskArguments
exit $LASTEXITCODE
