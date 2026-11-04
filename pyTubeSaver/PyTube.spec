# -*- mode: python ; coding: utf-8 -*-
import os

from PyInstaller.utils.hooks import collect_data_files


a = Analysis(
    ['PyTube.py'],
    pathex=[],
    binaries=[],
    # O pytubefix precisa em tempo de execução dos seus .js e do node.exe do nodejs_wheel.
    datas=[
        ('ffmpeg', 'ffmpeg'),
        ('youtube_logo.png', '.'),
        ('check_icon.png', '.'),
        ('success_icon.png', '.'),
        ('PyTube.ico', '.'),
    ]
    + collect_data_files('pytubefix')
    + collect_data_files('nodejs_wheel', includes=['node.exe']),
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
# As DLLs do FFmpeg já vão em ffmpeg/; sem este filtro, seriam copiadas de novo para a raiz.
ffmpeg_files = {name.lower() for name in os.listdir('ffmpeg')}
a.binaries = [entry for entry in a.binaries if entry[0].lower() not in ffmpeg_files]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='PyTube',
    icon='PyTube.ico',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
