"""The bundled ffmpeg: build.ps1, the PyInstaller spec and the README name the same archive and files."""

import ast
import re
import shutil
from pathlib import Path

import pytest

from sizeseekerweb.media_preview import Tools, find_tools

ROOT = Path(__file__).resolve().parent.parent
BUILD = (ROOT / "packaging" / "build.ps1").read_text(encoding="utf-8")
SPEC = (ROOT / "packaging" / "sizeseekerweb.spec").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")


def build_value(name: str) -> str:
    found = re.findall(rf'^\${name} = "([^"]+)"\r?$', BUILD, re.MULTILINE)
    assert len(found) == 1, name
    return found[0]


def build_files() -> list[str]:
    # a PowerShell list goes on in the next line after a comma
    m = re.search(r'^\$FfmpegFiles = ((?:"[^"]+",\s*)*"[^"]+")\r?$', BUILD, re.MULTILINE)
    assert m, "$FfmpegFiles is missing in build.ps1"
    return re.findall(r'"([^"]+)"', m.group(1))


def spec_files() -> list[str]:
    for node in ast.parse(SPEC).body:
        if isinstance(node, ast.Assign) and [t.id for t in node.targets if isinstance(t, ast.Name)] == ["FFMPEG_FILES"]:
            return list(ast.literal_eval(node.value))
    raise AssertionError("FFMPEG_FILES is missing in sizeseekerweb.spec")


def test_the_pinned_ffmpeg_is_the_lgpl_shared_build():
    assert re.fullmatch(r"ffmpeg-n[0-9.]+-\d+-g[0-9a-f]+-win64-lgpl-shared-[0-9.]+", build_value("FfmpegName"))
    assert re.fullmatch(r"[0-9a-f]{64}", build_value("FfmpegSha256"))


def test_build_and_spec_bundle_the_same_ffmpeg_files():
    files = build_files()
    assert files == spec_files()
    assert len(set(files)) == len(files)
    assert {"ffmpeg.exe", "ffprobe.exe", "LICENSE.txt"} <= set(files)
    dlls = [n for n in files if n.endswith(".dll")]
    assert dlls, "a shared build needs its DLLs"
    # only the two programs, the DLLs they load and the license text: no ffplay, no .lib/.def/.h
    assert set(files) == {"ffmpeg.exe", "ffprobe.exe", "LICENSE.txt", *dlls}


def test_the_readme_names_the_archive_and_every_file():
    assert f"`{build_value('FfmpegRelease')}`" in README
    assert f"`{build_value('FfmpegName')}.zip`" in README
    for name in build_files():
        assert f"`{name}`" in README, name


def test_the_programs_without_their_dlls_are_no_ffmpeg(tmp_path, caplog):
    folder = ROOT / "packaging" / "ffmpeg"
    files = build_files()
    if not all((folder / n).is_file() for n in files):
        pytest.skip("no shared ffmpeg build in packaging/ffmpeg (packaging\\build.ps1 -FfmpegOnly)")
    for name in ("ffmpeg.exe", "ffprobe.exe"):  # the DLLs stay behind
        shutil.copyfile(folder / name, tmp_path / name)
    assert find_tools([("bundled", tmp_path)], which=lambda name: None) == Tools()
    assert "does not run" in caplog.text
