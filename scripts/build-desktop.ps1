param([switch]$Zip, [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}$')][string]$BundleName = 'Agent Switch')

$ErrorActionPreference = 'Stop'
$projectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
function Assert-WorkspacePath([string]$Path) {
    $resolved = [IO.Path]::GetFullPath($Path)
    if (-not $resolved.StartsWith($projectRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'A build path resolves outside the project workspace.'
    }
    return $resolved
}
if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
    throw 'The desktop bundle must be built on Windows.'
}
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Create the project .venv and install requirements-desktop.txt first. See docs/desktop.md.'
}

Push-Location -LiteralPath $projectRoot
try {
    & $python -c "import struct, sys; assert sys.platform == 'win32' and struct.calcsize('P') == 8 and sys.version_info[:2] == (3, 13), 'Use 64-bit Python 3.13 for this desktop bundle'"
    if ($LASTEXITCODE -ne 0) { throw 'This build requires the project Windows x64 Python 3.13 environment.' }
    & $python -m pip check
    if ($LASTEXITCODE -ne 0) { throw 'The desktop dependency check failed.' }
    & $python (Join-Path $projectRoot 'scripts\make-icon.py')
    if ($LASTEXITCODE -ne 0) { throw 'Icon generation failed.' }

    # Build into a fresh task directory; preserve any previously delivered bundle.
    $buildStamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
    $stagingRoot = Join-Path $projectRoot ('.scratch\desktop-build\' + $buildStamp)
    $stagingDist = Join-Path $stagingRoot 'dist'
    & $python -m PyInstaller --noconfirm --distpath $stagingDist --workpath (Join-Path $stagingRoot 'work') (Join-Path $projectRoot 'AgentSwitch.spec')
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed; see the build output.' }

    $bundle = Assert-WorkspacePath (Join-Path $stagingDist 'Agent Switch')
    $executable = Join-Path $bundle 'Agent Switch.exe'
    if (-not (Test-Path -LiteralPath $executable -PathType Leaf)) {
        throw 'The expected desktop executable was not generated.'
    }
    $extensionSource = Assert-WorkspacePath (Join-Path $projectRoot 'browser-extension\agentrouter')
    if (-not (Test-Path -LiteralPath (Join-Path $extensionSource 'manifest.json') -PathType Leaf)) {
        throw 'The AgentRouter Chrome connection component is missing.'
    }
    $bundleExtensions = Assert-WorkspacePath (Join-Path $bundle 'browser-extension')
    New-Item -ItemType Directory -Path $bundleExtensions -Force | Out-Null
    Copy-Item -LiteralPath $extensionSource -Destination $bundleExtensions -Recurse
    if (-not (Test-Path -LiteralPath (Join-Path $bundleExtensions 'agentrouter\manifest.json') -PathType Leaf)) {
        throw 'The Chrome connection component was not copied into the portable bundle.'
    }
    $unexpected = Get-ChildItem -LiteralPath $bundle -File -Recurse | Where-Object {
        $_.Name -in @('state.json', 'auth.json', 'usage.sqlite3') -or
        $_.Extension -in @('.dpapi', '.sqlite3') -or
        $_.FullName -match '[\\/]\.runtime[\\/]'
    }
    if ($unexpected) { throw 'User-data filenames were found in the bundle; publication stopped.' }

    Copy-Item -LiteralPath (Join-Path $projectRoot 'README.md') -Destination (Join-Path $bundle 'README.md')
    Copy-Item -LiteralPath (Join-Path $projectRoot 'requirements-desktop.txt') -Destination (Join-Path $bundle 'requirements-desktop.txt')
    $bundleDocs = Join-Path $bundle 'docs'
    New-Item -ItemType Directory -Path $bundleDocs -Force | Out-Null
    foreach ($document in @('desktop.md', 'research.md', 'version-control.md')) {
        Copy-Item -LiteralPath (Join-Path $projectRoot ('docs\' + $document)) -Destination (Join-Path $bundleDocs $document)
    }
    $dist = Join-Path $projectRoot 'dist'
    New-Item -ItemType Directory -Path $dist -Force | Out-Null
    $destination = Assert-WorkspacePath (Join-Path $dist $BundleName)
    $previous = $null
    if (Test-Path -LiteralPath $destination) {
        $previous = Assert-WorkspacePath (Join-Path $dist ($BundleName + '.previous-' + $buildStamp))
        [IO.Directory]::Move($destination, $previous)
    }
    try {
        [IO.Directory]::Move($bundle, $destination)
    } catch {
        if ($previous -and -not (Test-Path -LiteralPath $destination)) {
            [IO.Directory]::Move($previous, $destination)
        }
        throw
    }
    Write-Host ('Desktop executable: ' + (Join-Path $destination 'Agent Switch.exe'))
    if ($Zip) {
        $archive = Join-Path $dist ('Agent-Switch-Windows-x64-' + $buildStamp + '.zip')
        Compress-Archive -LiteralPath $destination -DestinationPath $archive -CompressionLevel Optimal
        Write-Host ('Portable archive: ' + $archive)
    }
} finally {
    Pop-Location
}
