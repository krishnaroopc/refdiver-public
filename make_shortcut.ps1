<#
.SYNOPSIS
  Create a Desktop and a Start Menu shortcut for the packaged refdiver app.

.DESCRIPTION
  Run this yourself, after build_desktop.ps1 has produced dist\refdiver\refdiver.exe.
  It writes two files and nothing else:
    <your Desktop>\refdiver.lnk
    <your Start Menu>\Programs\refdiver.lnk
  Running it again replaces both shortcuts (safe to re-run). It does not touch the
  app, the database or the config, needs no admin rights and installs nothing.
  Delete the two .lnk files to undo it.

  By default the shortcut starts refdiver.exe --close-action quit, so the app uses
  its own data folder (%APPDATA%\refdiver). To make it use an existing library
  (for example the one in the repo root), pass -DataDir; the shortcut then starts
  refdiver.exe --data-dir "<that folder>". Stop `python -m refdiver watch` and the
  browser server first: only one program should write a library at a time.

.PARAMETER DataDir
  Folder holding config.local.toml and refdiver.sqlite. Optional.

.PARAMETER CloseAction
  What the window's close button does: quit (default: closing the window quits the
  app and stops the watcher) or hide (keep running in the tray). Passed to the exe
  as --close-action.

.PARAMETER Exe
  The exe to point at. Default: dist\refdiver\refdiver.exe next to this script.

.PARAMETER NoDesktop
  Do not create the Desktop shortcut.

.PARAMETER NoStartMenu
  Do not create the Start Menu shortcut.

.PARAMETER DryRun
  Print what would be created and stop without writing anything.

.EXAMPLE
  .\make_shortcut.ps1
  .\make_shortcut.ps1 -DataDir C:\Users\you\repos\refdiver
  .\make_shortcut.ps1 -DryRun
#>
[CmdletBinding()]
param(
    [string]$DataDir = '',
    [string]$Exe = '',
    [ValidateSet('quit', 'hide')][string]$CloseAction = 'quit',
    [switch]$NoDesktop,
    [switch]$NoStartMenu,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
$repo = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
if (-not $Exe) { $Exe = Join-Path $repo 'dist\refdiver\refdiver.exe' }

if (-not (Test-Path -LiteralPath $Exe -PathType Leaf)) {
    throw "Not found: $Exe. Run .\build_desktop.ps1 first (or pass -Exe)."
}
$Exe = (Resolve-Path -LiteralPath $Exe).Path

$arguments = '--close-action {0}' -f $CloseAction
if ($DataDir) {
    if (-not (Test-Path -LiteralPath $DataDir -PathType Container)) {
        throw "-DataDir is not an existing folder: $DataDir"
    }
    $arguments = '--data-dir "{0}" {1}' -f (Resolve-Path -LiteralPath $DataDir).Path, $arguments
}

$targets = @()
if (-not $NoDesktop) {
    $targets += Join-Path ([Environment]::GetFolderPath('Desktop')) 'refdiver.lnk'
}
if (-not $NoStartMenu) {
    $targets += Join-Path ([Environment]::GetFolderPath('Programs')) 'refdiver.lnk'
}
if ($targets.Count -eq 0) { throw 'Nothing to do: both -NoDesktop and -NoStartMenu were given.' }

Write-Host 'refdiver shortcuts'
Write-Host "  target:    $Exe"
Write-Host "  arguments: $(if ($arguments) { $arguments } else { '(none; data in %APPDATA%\refdiver)' })"
foreach ($path in $targets) {
    $state = if (Test-Path -LiteralPath $path) { 'replace' } else { 'create' }
    Write-Host "  will ${state}: $path"
}
if ($DryRun) {
    Write-Host 'Dry run: nothing was written.'
    return
}

$shell = New-Object -ComObject WScript.Shell
try {
    foreach ($path in $targets) {
        $shortcut = $shell.CreateShortcut($path)
        $shortcut.TargetPath = $Exe
        $shortcut.Arguments = $arguments
        $shortcut.WorkingDirectory = Split-Path -Parent $Exe
        $shortcut.IconLocation = "$Exe,0"
        $shortcut.Description = 'refdiver: your paper library'
        $shortcut.Save()
        Write-Host "Wrote $path"
    }
} finally {
    [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($shell)
}
