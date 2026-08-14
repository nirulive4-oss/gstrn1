# -*- mode: python ; coding: utf-8 -*-

import os
import glob

block_cipher = None

# Collect all XML data files and HTML / icons / DB files
datas = [
    ('gstr1_launcher_redesign.html', '.'),
    ('dashboard.html', '.'),
    ('logo.ico', '.'),
    ('logo.png', '.'),
    ('gstr1.db', '.'),
    ('launcher_config.json', '.'),
]

for xml_file in glob.glob('*.xml'):
    low = xml_file.lower()
    if not (low.startswith('temp_') or low.startswith('allmaster') or low == 'masters.xml' or low == 'vouchers.xml'):
        datas.append((xml_file, '.'))

a = Analysis(
    ['launcher.py'],
    pathex=['.'],
    binaries=[],
    datas=datas,
    hiddenimports=[
        'flask',
        'flask_cors',
        'webview',
        'clr',
        'lxml',
        'lxml.etree',
        'sqlite3',
        'ctypes',
        'urllib.request',
        'urllib.parse',
        'json',
        'socket',
        'threading',
        'subprocess',
        'time',
        'datetime',
        're',
        'app',
        'tally_xml_to_db',
        'tally_api',
        'tally_license',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='Trofeo_Launcher',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='logo.ico',
)
