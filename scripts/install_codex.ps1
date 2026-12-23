# One-click installer for zotero-live-mcp + Codex (Windows PowerShell).
# Usage:
#   .\scripts\install_codex.ps1
#   .\scripts\install_codex.ps1 -DryRun
#   .\scripts\install_codex.ps1 -Ref v0.2.0
#   .\scripts\install_codex.ps1 -Wheel .\zotero_live_mcp-0.2.0-py3-none-any.whl
[CmdletBinding()]
param(
    [string]$Ref = "v0.2.0",
    [string]$InstallHome = (Join-Path $HOME ".zotero-live-mcp"),
    [string]$Wheel = "",
    [string]$ServerName = "zotero-live",
    [string]$RepoUrl = "https://github.com/RIVER233/zotero-live-mcp.git",
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

$pyCmd = $null
if (Get-Command py -ErrorAction SilentlyContinue) {
    $pyCmd = @("py", "-3")
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $pyCmd = @("python")
} else {
    throw "Python 3.11-3.13 is required. Install Python first and retry."
}

$venvDir = Join-Path $InstallHome "venv"
$venvPy = Join-Path $venvDir "Scripts\python.exe"
$cliExe = Join-Path $venvDir "Scripts\zotero-live-mcp.exe"

New-Item -ItemType Directory -Force -Path $InstallHome | Out-Null
if (-not (Test-Path $venvPy)) {
    & $pyCmd[0] @($pyCmd[1..($pyCmd.Length - 1)]) -m venv $venvDir
}

& $venvPy -m pip install --upgrade pip | Out-Null

$localRoot = Split-Path -Parent $PSScriptRoot
$localPyproject = Join-Path $localRoot "pyproject.toml"
$isLocalRepo = (Test-Path $localPyproject) -and (Select-String -Path $localPyproject -Pattern 'name = "zotero-live-mcp"' -Quiet)

if ($Wheel) {
    & $venvPy -m pip install "${Wheel}[pdf]"
} elseif ($isLocalRepo) {
    & $venvPy -m pip install "${localRoot}[pdf]"
} else {
    & $venvPy -m pip install "zotero-live-mcp[pdf] @ git+${RepoUrl}@${Ref}"
}

Write-Host ""
& $cliExe doctor
if ($LASTEXITCODE -ne 0) {
    Write-Warning "doctor reported warnings above; review them if needed."
}

Write-Host ""
$setupArgs = @("setup", "codex", "--name", $ServerName)
if ($DryRun) {
    $setupArgs += "--dry-run"
}
& $cliExe @setupArgs

if (-not $DryRun) {
    Write-Host ""
    Write-Host "Done. Reload Codex and ask it to list your Zotero collections or search a paper."
}
