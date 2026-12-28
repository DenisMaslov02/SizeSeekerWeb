# Builds dist\SizeSeekerWeb\ (PyInstaller) and dist\SizeSeekerWeb-Setup-<version>.exe (Inno Setup).
# Usage (from the repo root):  powershell -ExecutionPolicy Bypass -File packaging\build.ps1
#   -FfmpegOnly        only put the pinned ffmpeg build into packaging\ffmpeg (development)
#   -FfmpegZip <path>  use an already downloaded archive instead of downloading (still checksum-checked)
param(
    [switch]$FfmpegOnly,
    [string]$FfmpegZip = ""
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

# ffmpeg/ffprobe for video previews: a pinned LGPL "shared" build (no --enable-gpl) for win64 from
# https://github.com/FFmpeg-Builds/FFmpeg-Builds (formerly BtbN/FFmpeg-Builds). Month-end builds are
# kept there long-term. Shared: two small programs and the DLLs both of them load, instead of two large
# programs with the same content. To update: pick another dated release, then change name, checksum and
# files together (and FFMPEG_FILES in sizeseekerweb.spec and the README; tests\test_ffmpeg_files.py checks it).
$FfmpegRelease = "autobuild-2026-11-30-12-45"
$FfmpegName = "ffmpeg-n9.1-7-gb19b76de55-win64-lgpl-shared-9.1"
$FfmpegSha256 = "6a8af335105d39a89a4314b03d913e5e2d37a54301ba3c88e9d4a02b04fdced7"
$FfmpegUrl = "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/$FfmpegRelease/$FfmpegName.zip"
# From bin\ of the archive: the two programs and the DLLs they import (no ffplay); LICENSE.txt from its top.
$FfmpegFiles = "ffmpeg.exe", "ffprobe.exe", "avcodec-63.dll", "avdevice-63.dll", "avfilter-12.dll", "avformat-63.dll",
    "avutil-61.dll", "swresample-7.dll", "swscale-10.dll", "LICENSE.txt"

function Get-Ffmpeg {
    $dest = Join-Path $root "packaging\ffmpeg"
    $stamp = Join-Path $dest "VERSION.txt"
    $complete = (Test-Path $stamp) -and -not ($FfmpegFiles | Where-Object { -not (Test-Path (Join-Path $dest $_)) })
    if ($complete -and ((Get-Content $stamp -Raw).Trim() -eq $FfmpegName)) {
        Write-Host "ffmpeg $FfmpegName is already in packaging\ffmpeg"
        return
    }
    $work = Join-Path ([IO.Path]::GetTempPath()) ("sizeseeker-ffmpeg-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $work | Out-Null
    try {
        if ($FfmpegZip) {
            $zip = (Resolve-Path $FfmpegZip).Path
            # packaging\ffmpeg is emptied below: an archive in it would be deleted before it is read
            # (GetFullPath on both sides: it makes the same of 8.3 names and of a dot after a folder name as of the rest)
            $full = [IO.Path]::GetFullPath((Convert-Path -LiteralPath $zip)).TrimEnd("\") + "\"
            if ($full.StartsWith([IO.Path]::GetFullPath($dest).TrimEnd("\") + "\", [StringComparison]::OrdinalIgnoreCase)) {
                throw "Put the ffmpeg archive outside packaging\ffmpeg, that folder is emptied before extracting: $zip"
            }
        } else {
            $zip = Join-Path $work "ffmpeg.zip"
            Write-Host "Downloading $FfmpegUrl"
            $ProgressPreference = "SilentlyContinue"  # the progress bar makes Invoke-WebRequest very slow
            Invoke-WebRequest -Uri $FfmpegUrl -OutFile $zip -UseBasicParsing
        }
        $hash = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($hash -ne $FfmpegSha256) { throw "ffmpeg archive checksum mismatch: expected $FfmpegSha256, got $hash" }

        Add-Type -AssemblyName System.IO.Compression.FileSystem
        # From an empty folder, also without the stamp (written again only after a complete extraction):
        # nothing of an older build, e.g. the large static programs, stays mixed in.
        if (Test-Path $dest) { Get-ChildItem -LiteralPath $dest -Force | Remove-Item -Recurse -Force }
        New-Item -ItemType Directory -Force -Path $dest | Out-Null
        $archive = [IO.Compression.ZipFile]::OpenRead($zip)
        try {
            foreach ($name in $FfmpegFiles) {
                $wanted = if ($name -eq "LICENSE.txt") { $name } else { "bin/$name" }
                $entry = $archive.GetEntry("$FfmpegName/$wanted")
                if (-not $entry) { throw "$wanted is missing in the ffmpeg archive" }
                [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, (Join-Path $dest $name), $true)
            }
        } finally {
            $archive.Dispose()
        }

        foreach ($tool in "ffmpeg.exe", "ffprobe.exe") {  # does not run either if one of its DLLs is missing
            $info = (& (Join-Path $dest $tool) -version) -join "`n"
            if ($LASTEXITCODE -ne 0) { throw "the extracted $tool does not run (exit code $LASTEXITCODE)" }
            if ($info -match "--enable-gpl|--enable-nonfree") { throw "the ffmpeg build is not LGPL - refusing to bundle it" }
        }
        Set-Content -Path $stamp -Value $FfmpegName -Encoding ascii
        Write-Host "ffmpeg $FfmpegName (LGPL) -> packaging\ffmpeg"
    } finally {
        Remove-Item -Recurse -Force $work  # own temp folder (download only)
    }
}

Get-Ffmpeg
if ($FfmpegOnly) { return }

$python = if (Test-Path ".venv\Scripts\python.exe") { ".venv\Scripts\python.exe" } else { "python" }
$version = & $python -c "import sizeseekerweb; print(sizeseekerweb.__version__)"
if ($LASTEXITCODE -ne 0) { throw "could not read version - is the package installed (pip install -e .[dev])?" }
Write-Host "Building SizeSeekerWeb $version"

& $python -m PyInstaller packaging\sizeseekerweb.spec --noconfirm --clean --distpath dist --workpath build
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

$iscc = @(
    (Get-Command ISCC.exe -ErrorAction SilentlyContinue).Source,
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $iscc) { throw "Inno Setup (ISCC.exe) not found - install it with: winget install JRSoftware.InnoSetup" }

& $iscc "/DAppVersion=$version" packaging\installer.iss
if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed" }
Write-Host "Done: dist\SizeSeekerWeb-Setup-$version.exe"
