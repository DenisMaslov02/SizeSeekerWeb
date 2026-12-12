# PyInstaller spec - build with:  pyinstaller packaging/sizeseekerweb.spec --noconfirm
# Produces dist/SizeSeekerWeb/ (one folder, no console window).
from pathlib import Path

ROOT = Path(SPECPATH).parent
FFMPEG = ROOT / "packaging" / "ffmpeg"  # filled by packaging/build.ps1 (pinned LGPL build)

missing = [n for n in ("ffmpeg.exe", "ffprobe.exe", "LICENSE.txt") if not (FFMPEG / n).is_file()]
if missing:
    raise SystemExit(f"packaging/ffmpeg is missing {', '.join(missing)} - run packaging/build.ps1")

a = Analysis(
    [str(ROOT / "packaging" / "launcher.py")],
    pathex=[str(ROOT)],
    # video previews: found by media_preview.tool_dirs() in <_MEIPASS>/ffmpeg
    binaries=[(str(FFMPEG / "ffmpeg.exe"), "ffmpeg"), (str(FFMPEG / "ffprobe.exe"), "ffmpeg")],
    datas=[
        (str(ROOT / "sizeseekerweb" / "static"), "sizeseekerweb/static"),
        (str(FFMPEG / "LICENSE.txt"), "ffmpeg"),
    ],
    hiddenimports=["pystray._win32"],
    excludes=["tkinter", "unittest", "pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="SizeSeekerWeb",
    icon=str(ROOT / "packaging" / "icon.ico"),
    console=False,
    version=str(ROOT / "packaging" / "version_info.txt"),
)

coll = COLLECT(exe, a.binaries, a.datas, name="SizeSeekerWeb")
