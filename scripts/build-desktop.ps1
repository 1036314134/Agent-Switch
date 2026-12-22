param([switch]$Zip, [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}$')][string]$BundleName = 'Agent Switch')

$ErrorActionPreference = 'Stop'
$projectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
function Assert-NoReparsePoint([string]$Path) {
    $current = [IO.Path]::GetFullPath($Path)
    while ($current -and $current.Length -ge $projectRoot.Length) {
        if (Test-Path -LiteralPath $current) {
            $item = Get-Item -LiteralPath $current -Force
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw "Refusing to use symlink/junction path during build: $current"
            }
        }
        if ($current.Equals($projectRoot, [StringComparison]::OrdinalIgnoreCase)) { break }
        $parent = Split-Path -Path $current -Parent
        if (-not $parent -or $parent -eq $current) { break }
        $current = $parent
    }
}
function Assert-WorkspacePath([string]$Path) {
    $resolved = [IO.Path]::GetFullPath($Path)
    if (-not $resolved.StartsWith($projectRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'A build path resolves outside the project workspace.'
    }
    Assert-NoReparsePoint $resolved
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

    # Build into a fresh task directory; validate all workspace paths before running PyInstaller.
    $buildStamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
    $stagingRoot = Assert-WorkspacePath (Join-Path $projectRoot ('.scratch\desktop-build\' + $buildStamp))
    $stagingDist = Assert-WorkspacePath (Join-Path $stagingRoot 'dist')
    $stagingWork = Assert-WorkspacePath (Join-Path $stagingRoot 'work')
    $dist = Assert-WorkspacePath (Join-Path $projectRoot 'dist')
    $destination = Assert-WorkspacePath (Join-Path $dist $BundleName)
    $extensionSource = Assert-WorkspacePath (Join-Path $projectRoot 'browser-extension\agentrouter')

    & $python -m PyInstaller --noconfirm --distpath $stagingDist --workpath $stagingWork (Join-Path $projectRoot 'AgentSwitch.spec')
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed; see the build output.' }

    $bundle = Assert-WorkspacePath (Join-Path $stagingDist 'Agent Switch')
    $executable = Join-Path $bundle 'Agent Switch.exe'
    if (-not (Test-Path -LiteralPath $executable -PathType Leaf)) {
        throw 'The expected desktop executable was not generated.'
    }
    $extensionAllowlist = @(
        'background.js', 'content.js', 'extension.css', 'manifest.json',
        'options.html', 'options.js', 'profile-flow.js', 'profile-page.js',
        'protocol.js', 'README.md'
    )
    $bundleExtensionDir = Assert-WorkspacePath (Join-Path $bundle 'browser-extension\agentrouter')
    New-Item -ItemType Directory -Path $bundleExtensionDir -Force | Out-Null
    foreach ($extFile in $extensionAllowlist) {
        $srcFile = Assert-WorkspacePath (Join-Path $extensionSource $extFile)
        if (-not (Test-Path -LiteralPath $srcFile -PathType Leaf)) {
            throw "Required Chrome connection component file is missing: $extFile"
        }
        Copy-Item -LiteralPath $srcFile -Destination (Join-Path $bundleExtensionDir $extFile)
    }

    Copy-Item -LiteralPath (Join-Path $projectRoot 'README.md') -Destination (Join-Path $bundle 'README.md')
    Copy-Item -LiteralPath (Join-Path $projectRoot 'requirements-desktop.txt') -Destination (Join-Path $bundle 'requirements-desktop.txt')
    if (-not (Test-Path -LiteralPath (Join-Path $bundle '_internal\agent_switch\research_guide.md') -PathType Leaf)) {
        throw 'Missing embedded MCP research guide.'
    }
    foreach ($resource in @('agent_switch\fingerprint_data\dubias.json', 'agent_switch\fingerprint_data\LICENSE.txt',
                            'web\model-checks.js', 'web\model-batch.js', 'web\model-checks.css')) {
        if (-not (Test-Path -LiteralPath (Join-Path $bundle ('_internal\' + $resource)) -PathType Leaf)) {
            throw "Missing model check resource: $resource"
        }
    }
    $bundleDocs = Assert-WorkspacePath (Join-Path $bundle 'docs')
    New-Item -ItemType Directory -Path $bundleDocs -Force | Out-Null
    foreach ($document in @('desktop.md', 'research.md', 'version-control.md', 'method-paper.md', 'research-iteration.md')) {
        Copy-Item -LiteralPath (Join-Path $projectRoot ('docs\' + $document)) -Destination (Join-Path $bundleDocs $document)
    }

    # Final post-copy audit including hidden files and reparse points.
    $allItems = Get-ChildItem -LiteralPath $bundle -Force -Recurse
    $reparse = $allItems | Where-Object { $_.Attributes -band [IO.FileAttributes]::ReparsePoint }
    if ($reparse) { throw 'Symlink or junction found in the bundle; publication stopped.' }
    $unexpected = $allItems | Where-Object { -not $_.PSIsContainer } | Where-Object {
        $_.Name -in @('state.json', 'research-tasks.json', 'model-checks.json', 'auth.json', 'usage.sqlite3', 'subagents.sqlite3', 'mcp_config.json', 'config.toml') -or
        $_.Extension -in @('.dpapi', '.sqlite3', '.db', '.bak', '.key', '.pem') -or
        $_.Name -like '.env*' -or
        $_.FullName -match '[\\/](?:\.runtime|backups)[\\/]'
    }
    if ($unexpected) { throw 'User-data or sensitive filenames were found in the bundle; publication stopped.' }

    New-Item -ItemType Directory -Path $dist -Force | Out-Null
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
