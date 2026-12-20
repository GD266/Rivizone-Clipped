# -*- mode: python ; coding: utf-8 -*-
"""Build RiviZoneClipped.exe (a folder of files that the Windows installer wraps)."""
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

root = Path(SPECPATH).resolve().parent

datas = [
    (str(root / "web"), "web"),
    (str(root / "studio" / "fonts"), "studio/fonts"),
    (str(root / "studio" / "emoji"), "studio/emoji"),
    (str(root / "studio" / "models"), "studio/models"),
]
datas += collect_data_files("yt_dlp_ejs")
datas += collect_data_files("yt_dlp")

# sherpa-onnx loads its own DLLs next to the .pyd file
binaries = collect_dynamic_libs("sherpa_onnx")

hiddenimports = (
    ["sherpa_onnx", "yt_dlp", "yt_dlp_ejs", "sqlalchemy.dialects.sqlite", "multipart", "python_multipart"]
    + collect_submodules("studio")
    + collect_submodules("uvicorn")
    + collect_submodules("yt_dlp.extractor")
)

a = Analysis(
    [str(root / "tools" / "windows_app.py")],
    pathex=[str(root)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter.test", "test", "tests"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="RiviZoneClipped",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(root / "web" / "brand" / "rivizone.ico"),
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="RiviZoneClipped",
)
