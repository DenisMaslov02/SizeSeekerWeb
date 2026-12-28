"""packaging/build.ps1: what Get-Ffmpeg does with an archive given by -FfmpegZip.

The real function is taken out of build.ps1 (not the script around it, which would build) and run in Windows
PowerShell with the repo root, TEMP and the pinned values inside tmp_path: a small archive made here, no download.
"""

import hashlib
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="build.ps1 runs in Windows PowerShell")

BUILD = Path(__file__).resolve().parent.parent / "packaging" / "build.ps1"
NAME = "ffmpeg-test-build"
ENTRIES = {"ffmpeg.exe": "bin/ffmpeg.exe", "ffprobe.exe": "bin/ffprobe.exe", "LICENSE.txt": "LICENSE.txt"}
REFUSED = "Put the ffmpeg archive outside packaging\\ffmpeg"

DRIVER = r"""
param([string]$BuildScript, [string]$RepoRoot, [string]$Archive, [string]$ArchiveName, [string]$ArchiveSha256,
      [string]$ResultFile)
$ErrorActionPreference = "Stop"
if (-not [IO.Path]::GetTempPath().StartsWith($env:TEMP)) { throw "TEMP is not the test folder" }
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($BuildScript, [ref]$null, [ref]$errors)
if ($errors) { throw "build.ps1 does not parse: $errors" }
$fn = $ast.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq "Get-Ffmpeg" }, $true)
if (-not $fn) { throw "Get-Ffmpeg is missing in build.ps1" }
. ([scriptblock]::Create($fn.Extent.Text))

# what build.ps1 sets before it calls Get-Ffmpeg, here in the test folder and with no address to download from
$root = $RepoRoot
Set-Location $root
$FfmpegName = $ArchiveName
$FfmpegSha256 = $ArchiveSha256
$FfmpegUrl = "no-download-in-tests"
$FfmpegFiles = "ffmpeg.exe", "ffprobe.exe", "LICENSE.txt"
$FfmpegZip = $Archive

$result = @{ threw = $false; message = ""; type = ""; line = "" }
try {
    Get-Ffmpeg
} catch {
    $result.threw = $true
    $result.message = $_.Exception.Message
    $result.type = $_.Exception.GetType().FullName
    $result.line = "$($_.InvocationInfo.Line)".Trim()
}
[IO.File]::WriteAllText($ResultFile, (ConvertTo-Json $result), (New-Object Text.UTF8Encoding $false))
"""


def make_archive(path: Path) -> str:
    """The layout of the real archive (<name>/bin/<program>, <name>/LICENSE.txt, "/" in the names); its SHA-256."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for entry in ENTRIES.values():
            archive.writestr(f"{NAME}/{entry}", f"{entry} of the archive")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot(folder: Path) -> dict[str, bytes | None]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() if p.is_file() else None for p in folder.rglob("*")}


def run_get_ffmpeg(tmp_path: Path, repo: Path, archive: str, sha256: str) -> dict:
    temp = tmp_path / "temp"
    temp.mkdir()
    driver = tmp_path / "driver.ps1"
    driver.write_text(DRIVER, encoding="ascii")
    result = tmp_path / "result.json"
    # Without PSModulePath: started under pwsh 7 (the shell of the CI), Windows PowerShell inherits pwsh's module
    # path and knew no Get-FileHash there (CI run 52275019646). Left out, it takes its own default path.
    env = {key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"}
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(driver),
         "-BuildScript", str(BUILD), "-RepoRoot", str(repo), "-Archive", archive, "-ArchiveName", NAME,
         "-ArchiveSha256", sha256, "-ResultFile", str(result)],
        capture_output=True, text=True, errors="replace", timeout=120, cwd=tmp_path,
        env={**env, "TEMP": str(temp), "TMP": str(temp)},
    )
    assert proc.returncode == 0 and result.is_file(), proc.stdout + proc.stderr
    return json.loads(result.read_text(encoding="utf-8"))


def older_build(repo: Path) -> Path:
    dest = repo / "packaging" / "ffmpeg"
    dest.mkdir(parents=True)
    (dest / "VERSION.txt").write_text("older-build")
    (dest / "ffmpeg.exe").write_text("older program")
    return dest


def short_name(path: Path) -> str:
    """The 8.3 form of ``path``, as Windows gives it (the same path where 8.3 names are switched off)."""
    import ctypes

    buffer = ctypes.create_unicode_buffer(1024)
    size = ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, len(buffer))
    assert 0 < size < len(buffer), ctypes.GetLastError()
    return buffer.value


@pytest.mark.parametrize("given", ["full path", "other case", "relative to the repo", "the folder itself",
                                   "dot after the folder", "8.3 name"])
def test_an_archive_inside_packaging_ffmpeg_is_refused_before_anything_is_removed(tmp_path, given):
    # packaging\ffmpeg is emptied before extracting: an archive put there by hand was deleted unread (1.3.1)
    repo = tmp_path / "repo"
    dest = older_build(repo)
    archive = dest / "downloaded-by-hand.zip"
    sha256 = make_archive(archive)
    if given == "8.3 name":
        (repo / "packaging" / "ffmpeg-other").mkdir()  # so that packaging and its folders have names longer than 8.3
        if short_name(archive) == str(archive):
            pytest.skip("no 8.3 names on this drive")
    given_as = {
        "full path": str(archive),
        "other case": str(repo / "PACKAGING" / "FFMPEG" / archive.name),
        "relative to the repo": "packaging\\ffmpeg\\" + archive.name,  # build.ps1 runs in the repo root
        "the folder itself": str(dest),
        "dot after the folder": str(repo / "packaging") + "\\ffmpeg.\\" + archive.name,  # Windows drops the dot
        "8.3 name": short_name(archive),
    }[given]
    before = snapshot(dest)

    outcome = run_get_ffmpeg(tmp_path, repo, given_as, sha256)

    assert outcome["threw"] and REFUSED in outcome["message"], outcome
    assert archive.is_file()
    assert snapshot(dest) == before


@pytest.mark.parametrize("place", ["download/ffmpeg.zip", "repo/packaging/ffmpeg2/ffmpeg.zip", "repo/packaging/ffmpeg.zip"])
def test_an_archive_elsewhere_is_extracted_into_the_emptied_folder_and_kept(tmp_path, place):
    repo = tmp_path / "repo"
    dest = older_build(repo)
    (dest / "ffmpeg-static-leftover.exe").write_text("older program")
    archive = tmp_path / place
    sha256 = make_archive(archive)
    content = archive.read_bytes()

    outcome = run_get_ffmpeg(tmp_path, repo, str(archive), sha256)

    # emptied and extracted; then the -version run stops: the extracted "programs" are no programs, so no stamp
    assert outcome["threw"] and REFUSED not in outcome["message"], outcome
    assert outcome["type"].endswith("ApplicationFailedException") and "-version" in outcome["line"], outcome
    assert snapshot(dest) == {name: f"{entry} of the archive".encode() for name, entry in ENTRIES.items()}
    assert archive.read_bytes() == content
