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

# ffmpeg/ffprobe for video previews: a pinned LGPL build (no --enable-gpl) for win64 from
# https://github.com/FFmpeg-Builds/FFmpeg-Builds (formerly BtbN/FFmpeg-Builds). Month-end builds are
# kept there long-term. To update: pick another dated release, then change all three values together.
$FfmpegRelease = "autobuild-2026-11-30-12-45"
$FfmpegName = "ffmpeg-n9.1-7-gb19b76de55-win64-lgpl-9.1"
$FfmpegSha256 = "b6542fbb6d391bab3c52f77210e2403b3804b90241c3099f8497d8f4ca772536"
$FfmpegUrl = "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/$FfmpegRelease/$FfmpegName.zip"

function Get-Ffmpeg {
    $dest = Join-Path $root "packaging\ffmpeg"
    $stamp = Join-Path $dest "VERSION.txt"
    $files = "ffmpeg.exe", "ffprobe.exe", "LICENSE.txt"
    $complete = (Test-Path $stamp) -and -not ($files | Where-Object { -not (Test-Path (Join-Path $dest $_)) })
    if ($complete -and ((Get-Content $stamp -Raw).Trim() -eq $FfmpegName)) {
        Write-Host "ffmpeg $FfmpegName is already in packaging\ffmpeg"
        return
    }
    $work = Join-Path ([IO.Path]::GetTempPath()) ("sizeseeker-ffmpeg-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $work | Out-Null
    try {
        if ($FfmpegZip) {
            $zip = (Resolve-Path $FfmpegZip).Path
        } else {
            $zip = Join-Path $work "ffmpeg.zip"
            Write-Host "Downloading $FfmpegUrl"
            $ProgressPreference = "SilentlyContinue"  # the progress bar makes Invoke-WebRequest very slow
            Invoke-WebRequest -Uri $FfmpegUrl -OutFile $zip -UseBasicParsing
        }
        $hash = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($hash -ne $FfmpegSha256) { throw "ffmpeg archive checksum mismatch: expected $FfmpegSha256, got $hash" }

        Add-Type -AssemblyName System.IO.Compression.FileSystem
        New-Item -ItemType Directory -Force -Path $dest | Out-Null
        if (Test-Path $stamp) { Remove-Item $stamp }  # written again only after a complete extraction
        $archive = [IO.Compression.ZipFile]::OpenRead($zip)
        try {
            foreach ($wanted in "bin/ffmpeg.exe", "bin/ffprobe.exe", "LICENSE.txt") {
                $entry = $archive.GetEntry("$FfmpegName/$wanted")
                if (-not $entry) { throw "$wanted is missing in the ffmpeg archive" }
                $target = Join-Path $dest (Split-Path $wanted -Leaf)
                [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $target, $true)
            }
        } finally {
            $archive.Dispose()
        }

        $info = (& (Join-Path $dest "ffmpeg.exe") -version) -join "`n"
        if ($LASTEXITCODE -ne 0) { throw "the extracted ffmpeg.exe does not run" }
        if ($info -match "--enable-gpl|--enable-nonfree") { throw "the ffmpeg build is not LGPL - refusing to bundle it" }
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
