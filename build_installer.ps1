<#
.SYNOPSIS
  Build the Windows installer (dist\installer\refdiver-<version>-setup.exe) with Inno Setup.

.DESCRIPTION
  Run build_desktop.ps1 first: this packs dist\refdiver. The installer is per-user (no
  administrator rights), adds a Start Menu entry (and an optional Desktop shortcut), asks once for
  the Crossref contact address and writes %APPDATA%\refdiver\config.local.toml if there is none.
  Uninstalling removes the program, never the library in %APPDATA%\refdiver.

  Inno Setup 6 is found on PATH, in the per-user or system Program Files folder. Install it with
  `winget install JRSoftware.InnoSetup`.

.PARAMETER DryRun
  Print what would be run, then stop.
#>
[CmdletBinding()]
param([switch]$DryRun)

$ErrorActionPreference = 'Stop'
$repo = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$script = Join-Path $repo 'packaging\installer\refdiver.iss'
$app = Join-Path $repo 'dist\refdiver\refdiver.exe'

$version = (Select-String -Path (Join-Path $repo 'refdiver\__init__.py') -Pattern '^__version__\s*=\s*"([^"]+)"').Matches[0].Groups[1].Value
if (-not $version) { throw 'Could not read __version__ from refdiver\__init__.py.' }

$candidates = @(
    (Get-Command ISCC.exe -ErrorAction SilentlyContinue).Source,
    (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe'),
    (Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6\ISCC.exe'),
    (Join-Path $env:ProgramFiles 'Inno Setup 6\ISCC.exe')
) | Where-Object { $_ -and (Test-Path -LiteralPath $_) }
$iscc = $candidates | Select-Object -First 1
if (-not $iscc) { throw 'Inno Setup 6 not found. Install it with: winget install JRSoftware.InnoSetup' }
if (-not (Test-Path -LiteralPath $app)) { throw "Missing $app. Run .\build_desktop.ps1 first." }

Write-Host "refdiver installer $version"
Write-Host "  compiler: $iscc"
Write-Host "  script:   $script"
Write-Host "  result:   $(Join-Path $repo "dist\installer\refdiver-$version-setup.exe")"
if ($DryRun) { Write-Host 'Dry run: nothing was changed.'; return }

& $iscc "/DAppVersion=$version" $script
if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed (exit $LASTEXITCODE)." }
