# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec for RegMiner.

Build (on Windows -- PyInstaller does not cross-compile):

    .venv\\Scripts\\activate
    pip install pyinstaller
    pyinstaller regminer.spec

Output: dist\\RegMiner\\RegMiner.exe -- ship the whole dist\\RegMiner folder.

Deliberately a ONE-FOLDER build, not one-file. RegMiner uses multiprocessing with
the "spawn" start method, so every OCR worker re-launches this executable. A
one-file build would re-extract the entire archive for each worker. The
mp.freeze_support() call at the bottom of regminer.py is what makes a frozen build
work at all -- do not remove it.

Tesseract is NOT bundled. The frozen app discovers an installed tesseract.exe at
runtime through the usual Program Files / PATH / Chocolatey probes, so the machine
running the .exe still needs:

    winget install UB-Mannheim.TesseractOCR
"""

block_cipher = None


a = Analysis(
    ['winminer.py'],
    pathex=[],
    binaries=[],
    datas=[],
    hiddenimports=[
        # Optional imports are wrapped in try/except with HAVE_* flags, so
        # PyInstaller's static analysis cannot always see them.
        'fitz',
        'pymupdf',
        'pypdf',
        'pytesseract',
        'PIL',
        'PIL._tkinter_finder',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # s3scan.py in this repo pulls in the whole async AWS stack. It is a
        # separate, unrelated tool -- keep it out of the RegMiner bundle.
        'aiobotocore',
        'botocore',
        'boto3',
        'aiohttp',
        'uvloop',
        'tenacity',
        'tqdm',
        # Not used by RegMiner, and each adds tens of MB.
        'pdf2image',
        'numpy',
        'matplotlib',
        'pytest',
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='RegMiner',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    # Set console=True for your FIRST build so startup errors are visible.
    # Switch to False for the copy you distribute.
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    # icon='regminer.ico',  # drop an .ico next to this spec and uncomment
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='RegMiner',
)
