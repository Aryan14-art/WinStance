# -*- mode: python ; coding: utf-8 -*-
import os
from PyInstaller.utils.hooks import collect_all

ROOT_DIR = SPECPATH
datas = [(os.path.join(ROOT_DIR, 'ui'), 'ui'), (os.path.join(ROOT_DIR, 'assets'), 'assets')]
binaries = []
hiddenimports = ['pystray._win32', 'clr_loader', 'pythonnet', 'pynvml']
tmp_ret = collect_all('webview')
datas += tmp_ret[0]
binaries += tmp_ret[1]
hiddenimports += tmp_ret[2]


a = Analysis(
    [os.path.join(ROOT_DIR, 'main.py')],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='WinStance',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[os.path.join(ROOT_DIR, 'assets', 'app.ico')],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='WinStance',
)

import shutil as _shutil

_shutil.copy2(
    os.path.join(ROOT_DIR, 'WinStance.exe.config'),
    os.path.join(DISTPATH, 'WinStance', 'WinStance.exe.config'),
)
