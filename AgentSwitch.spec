# Build with the project virtual environment and scripts/build-desktop.ps1.
import ast
from importlib import metadata
from pathlib import Path

from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo, StringFileInfo, StringStruct, StringTable,
    VarFileInfo, VarStruct, VSVersionInfo,
)


project = Path(SPECPATH).resolve()
module = ast.parse((project / 'agent_switch' / '__init__.py').read_text(encoding='utf-8'))
version_text = next(
    ast.literal_eval(node.value)
    for node in module.body
    if isinstance(node, ast.Assign)
    and any(isinstance(target, ast.Name) and target.id == '__version__' for target in node.targets)
)
version_parts = tuple(int(part) for part in version_text.split('.'))
version_tuple = (version_parts + (0, 0, 0, 0))[:4]
version_info = VSVersionInfo(
    ffi=FixedFileInfo(
        filevers=version_tuple, prodvers=version_tuple, mask=0x3F,
        flags=0, OS=0x40004, fileType=0x1, subtype=0, date=(0, 0),
    ),
    kids=[
        StringFileInfo([StringTable('040904B0', [
            StringStruct('FileDescription', 'Agent Switch desktop'),
            StringStruct('FileVersion', version_text),
            StringStruct('InternalName', 'AgentSwitch'),
            StringStruct('OriginalFilename', 'Agent Switch.exe'),
            StringStruct('ProductName', 'Agent Switch'),
            StringStruct('ProductVersion', version_text),
        ])]),
        VarFileInfo([VarStruct('Translation', [1033, 1200])]),
    ],
)
datas = [
    (str(project / 'web' / name), 'web')
    for name in ('index.html', 'app.js', 'model-checks.js', 'model-batch.js', 'model-checks.css', 'style.css', 'appearance.css', 'filters.css', 'scenery.svg', 'courier.svg',
                 'browser-connect.html', 'browser-connect.js', 'codex.png', 'antigravity.svg', 'devin.svg')
]
datas.append((str(project / 'agent_switch' / 'anyrouter_login.cjs'), 'agent_switch'))
datas.append((str(project / 'agent_switch' / 'anyrouter_checkin.cjs'), 'agent_switch'))
datas.append((str(project / 'agent_switch' / 'agentrouter_login.cjs'), 'agent_switch'))
datas.append((str(project / 'agent_switch' / 'research_guide.md'), 'agent_switch'))
for name in ('dubias.json', 'LICENSE.txt'):
    datas.append((str(project / 'agent_switch' / 'fingerprint_data' / name), 'agent_switch/fingerprint_data'))
datas += [
    (str(project / 'assets' / name), 'assets')
    for name in ('app.ico', 'app.svg')
]

# Include upstream licenses without copying whole site-packages or user data.
for distribution in metadata.distributions():
    distribution_name = distribution.metadata.get('Name', 'dependency')
    for entry in distribution.files or ():
        metadata_dir = next((part for part in entry.parts[:-1] if part.endswith('.dist-info')), None)
        if not metadata_dir:
            continue
        if entry.name.lower().startswith(('license', 'copying', 'notice')):
            source = distribution.locate_file(entry)
            if source.is_file():
                target = 'third_party_licenses/' + distribution_name
                # Vendored distributions often each ship a file named LICENSE.
                if metadata_dir != entry.parts[0]:
                    target += '/' + metadata_dir.removesuffix('.dist-info')
                datas.append((str(source), target))

# pywebview 6.2.1 supplies its own hook for webview/lib and webview/js.
# Contributed clr/clr_loader hooks collect Python.Runtime.dll and CLR loaders.
# The Windows modules are explicit because both packages select backends at runtime.
# Native capabilities stay limited to the functions registered with window.expose;
# freezing does not publish additional backend objects to the embedded document.
a = Analysis(
    [str(project / 'desktop_entry.py')],
    pathex=[str(project)],
    binaries=[],
    datas=datas,
    hiddenimports=[
        'webview.platforms.winforms',
        'webview.platforms.edgechromium',
        'pystray._win32',
        'clr',
        'pythonnet',
        'clr_loader',
        'tzdata',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'PyQt5', 'PyQt6', 'PySide2', 'PySide6', 'qtpy', 'cefpython3',
        'webview.platforms.qt', 'webview.platforms.gtk',
        'webview.platforms.cocoa', 'webview.platforms.android',
        'webview.platforms.cef',
        'pystray._appindicator', 'pystray._darwin', 'pystray._gtk',
        'pystray._xorg', 'pytest', 'tkinter',
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='Agent Switch',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(project / 'assets' / 'app.ico'),
    version=version_info,
)
collection = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name='Agent Switch',
)
