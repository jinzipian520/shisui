# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all

w_datas, w_bins, w_hidden = collect_all('winrt')

a = Analysis(
    ['app.py'],
    pathex=[],
    binaries=w_bins,
    datas=[('dashboard.html', '.'), ('demo.html', '.'), ('probe.js', '.'), ('media', 'media')] + w_datas,
    hiddenimports=[
        'pystray._win32', 'PIL.Image', 'PIL.ImageDraw', 'server', 'douyin_pc',
        'winrt.windows.media.ocr', 'winrt.windows.graphics.imaging',
        'winrt.windows.storage.streams', 'winrt.windows.globalization',
        'winrt.windows.foundation',
    ] + w_hidden,
    hookspath=[],
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='Glean',
          debug=False, strip=False, upx=False, console=False, icon='app.ico')
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name='Glean')
