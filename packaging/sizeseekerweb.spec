# PyInstaller spec - build with:  pyinstaller packaging/sizeseekerweb.spec --noconfirm
# Produces dist/SizeSeekerWeb/ (one folder, no console window).
from pathlib import Path

ROOT = Path(SPECPATH).parent
FFMPEG = ROOT / "packaging" / "ffmpeg"  # filled by packaging/build.ps1 (pinned LGPL shared build)
# the same list as $FfmpegFiles in packaging/build.ps1: the two programs, the DLLs they load, the license text
FFMPEG_FILES = (
    "ffmpeg.exe", "ffprobe.exe", "avcodec-63.dll", "avdevice-63.dll", "avfilter-12.dll", "avformat-63.dll",
    "avutil-61.dll", "swresample-7.dll", "swscale-10.dll", "LICENSE.txt",
)

missing = [n for n in FFMPEG_FILES if not (FFMPEG / n).is_file()]
if missing:
    raise SystemExit(f"packaging/ffmpeg is missing {', '.join(missing)} - run packaging/build.ps1")

a = Analysis(
    [str(ROOT / "packaging" / "launcher.py")],
    pathex=[str(ROOT)],
    datas=[
        (str(ROOT / "sizeseekerweb" / "static"), "sizeseekerweb/static"),
    ],
    hiddenimports=["pystray._win32"],
    excludes=["tkinter", "unittest", "pytest"],
    noarchive=False,
)

# HEIC/HEIF pictures (media_preview): the analysis brings pi-heif, its pyd and the DLLs it loads. The build stops if
# one of them is missing. The licences of pi-heif and of these libraries go to licenses/pi-heif, see the README.txt
# there (packaging/licenses/pi-heif).
import importlib.metadata

try:
    PI_HEIF = importlib.metadata.distribution("pi-heif")
except importlib.metadata.PackageNotFoundError:
    raise SystemExit("pi-heif is not installed - pip install -e .[dev]") from None
bundled = {Path(dest).name.lower() for dest, _source, _kind in a.binaries}
heif_binaries = [f.name for f in PI_HEIF.files if f.suffix.lower() in (".pyd", ".dll")]
heif_missing = [name for name in heif_binaries if name.lower() not in bundled]
if not heif_binaries or heif_missing:
    raise SystemExit(f"the build lacks pi-heif's {', '.join(heif_missing) or 'binaries'}")
heif_licenses = [Path(PI_HEIF.locate_file(f)) for f in PI_HEIF.files if f.parent.name == "licenses"]
heif_licenses += sorted((ROOT / "packaging" / "licenses" / "pi-heif").glob("*.txt"))
a.datas += [(f"licenses/pi-heif/{path.name}", str(path), "DATA") for path in heif_licenses]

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

# Video previews: media_preview.tool_dirs() finds ffmpeg in <_MEIPASS>/ffmpeg, the DLLs next to the programs. These
# files go to COLLECT unchanged, past Analysis: Analysis looks into every program it gets (also one given as a data
# file, it reclassifies those) and would collect the DLLs of ffmpeg.exe a second time into the top folder.
ffmpeg = [(str(Path("ffmpeg") / n), str(FFMPEG / n), "DATA") for n in FFMPEG_FILES]

coll = COLLECT(exe, a.binaries, a.datas, ffmpeg, name="SizeSeekerWeb")
