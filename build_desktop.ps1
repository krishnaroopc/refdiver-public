<#
.SYNOPSIS
  Build the refdiver desktop app (PyInstaller onedir) into dist\refdiver.

.DESCRIPTION
  Runs refdiver-desktop.spec with the repo's .venv Python. Writes only inside this
  repo: build\ (work files) and dist\refdiver\ (the result: refdiver.exe, the
  console variant refdiver-console.exe and their libraries). Nothing is written
  into refdiver\, and no database, config or PDF is touched.

  If PyInstaller is not installed in the venv, the pinned build requirements
  (requirements-build.txt) are installed into that venv with pip (no admin, no
  system install). Re-running is safe: build\ and dist\refdiver are rebuilt from
  scratch each time.

.PARAMETER Python
  Python to build with. Default: .venv\Scripts\python.exe in this repo.

.PARAMETER DryRun
  Print what would be run and changed, then stop without doing anything.

.EXAMPLE
  .\build_desktop.ps1
  .\build_desktop.ps1 -DryRun
#>
[CmdletBinding()]
param(
    [string]$Python = '',
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
$repo = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
if (-not $Python) { $Python = Join-Path $repo '.venv\Scripts\python.exe' }
$spec = Join-Path $repo 'refdiver-desktop.spec'
$reqBuild = Join-Path $repo 'requirements-build.txt'
$work = Join-Path $repo 'build'
$dist = Join-Path $repo 'dist'
$out = Join-Path $dist 'refdiver'

if (-not (Test-Path -LiteralPath $Python)) {
    throw "Python not found: $Python (create the venv first, or pass -Python)."
}
foreach ($file in @($spec, $reqBuild)) {
    if (-not (Test-Path -LiteralPath $file)) { throw "Missing file: $file" }
}

function Get-PinnedVersion([string]$Package) {
    $line = Get-Content -LiteralPath $reqBuild | Where-Object { $_ -match "^\s*$Package\s*==\s*(\S+)" }
    if (-not $line) { throw "$Package is not pinned in requirements-build.txt" }
    return ([regex]::Match($line, '==\s*(\S+)')).Groups[1].Value
}

function Get-InstalledPyInstaller {
    # Plain pip query; a missing package gives an empty result, not an error.
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $text = & $Python -m pip show pyinstaller 2>$null
    } finally {
        $ErrorActionPreference = $previous
    }
    $match = $text | Select-String -Pattern '^Version:\s*(\S+)'
    if ($match) { return $match.Matches[0].Groups[1].Value }
    return $null
}

$pinned = Get-PinnedVersion 'pyinstaller'
$installed = Get-InstalledPyInstaller
$needInstall = ($installed -ne $pinned)

Write-Host "refdiver desktop build"
Write-Host "  repo:      $repo"
Write-Host "  python:    $Python"
Write-Host "  pyinstaller: pinned $pinned, installed $(if ($installed) { $installed } else { 'none' })"
if ($needInstall) {
    Write-Host "  will run:  $Python -m pip install -r requirements-build.txt   (into that environment only)"
}
Write-Host "  will delete and recreate: $work and $out"
Write-Host "  will run:  $Python -m PyInstaller --noconfirm --clean --workpath build --distpath dist refdiver-desktop.spec"
Write-Host "  result:    $out\refdiver.exe (windowed) and refdiver-console.exe"
if ($DryRun) {
    Write-Host "Dry run: nothing was changed."
    return
}

if ($needInstall) {
    $ErrorActionPreference = 'Continue'  # pip warnings on stderr must not abort (see below)
    & $Python -m pip install -r $reqBuild
    $ErrorActionPreference = 'Stop'
    if ($LASTEXITCODE -ne 0) { throw "pip install of the build requirements failed (exit $LASTEXITCODE)." }
}

# Remove only the two folders this script owns, and only if they sit inside the repo.
foreach ($folder in @($work, $out)) {
    if (Test-Path -LiteralPath $folder) {
        $resolved = (Resolve-Path -LiteralPath $folder).Path
        if (-not $resolved.StartsWith($repo + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
            throw "Refusing to delete a folder outside the repo: $resolved"
        }
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}

Push-Location $repo
$oldBytecode = $env:PYTHONDONTWRITEBYTECODE
try {
    # PyInstaller hooks may import packages; keep them from writing __pycache__ into refdiver\.
    $env:PYTHONDONTWRITEBYTECODE = '1'
    # PyInstaller logs to stderr. With 'Stop', Windows PowerShell 5.1 turns each stderr line
    # into a terminating error when the output is redirected (.\build_desktop.ps1 *> log),
    # which aborted the build after dist\refdiver was deleted; judge by the exit code instead.
    $ErrorActionPreference = 'Continue'
    & $Python -m PyInstaller --noconfirm --clean --workpath $work --distpath $dist $spec
    $code = $LASTEXITCODE
    $ErrorActionPreference = 'Stop'
    if ($code -ne 0) { throw "PyInstaller failed (exit $code)." }
} finally {
    $env:PYTHONDONTWRITEBYTECODE = $oldBytecode
    Pop-Location
}

$exe = Join-Path $out 'refdiver.exe'
if (-not (Test-Path -LiteralPath $exe)) { throw "Build finished but $exe is missing." }
$bytes = (Get-ChildItem -LiteralPath $out -Recurse -File | Measure-Object -Property Length -Sum).Sum
Write-Host ("Built {0} ({1:N0} MB in {2})" -f $exe, ($bytes / 1MB), $out)
