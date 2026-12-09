<#
.SYNOPSIS
    Installs missing Windows prerequisites for WinToIOSFlutter (skips tools already installed).
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\setup.ps1
    powershell -ExecutionPolicy Bypass -File .\setup.ps1 -SkipDocker
#>
param(
    [switch]$SkipDocker
)

$ErrorActionPreference = "Continue"

if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
    Write-Error "winget was not found. Install 'App Installer' from Microsoft Store and retry."
    exit 1
}

$tools = @(
    @{ Name = "Python 3.12";          Cmd = "python"; Id = "Python.Python.3.12"; Alt = "" },
    @{ Name = "Git for Windows";      Cmd = "git";    Id = "Git.Git";            Alt = "" },
    @{ Name = "GitHub CLI (gh)";      Cmd = "gh";     Id = "GitHub.cli";         Alt = "" },
    @{ Name = "Apple USB Driver";     Cmd = "";       Id = "Apple.iTunes";       Alt = "9NP83LWLPZ9K" },
    @{ Name = "uv (Python CLI tool)"; Cmd = "uv";     Id = "astral-sh.uv";       Alt = "" }
)

if (-not $SkipDocker) {
    $tools += @{ Name = "Docker Desktop (Free Apple ID)"; Cmd = "docker"; Id = "Docker.DockerDesktop"; Alt = "" }
}

foreach ($tool in $tools) {
    $hasCmd = $tool.Cmd -and (Get-Command $tool.Cmd -ErrorAction SilentlyContinue)
    winget list -e --id $tool.Id *> $null
    $hasPkg = ($LASTEXITCODE -eq 0)
    if (-not $hasPkg -and $tool.Alt) {
        winget list -e --id $tool.Alt *> $null
        $hasPkg = ($LASTEXITCODE -eq 0)
    }

    if ($hasCmd -or $hasPkg) {
        Write-Host "[SKIP] $($tool.Name) is already installed." -ForegroundColor Green
    } else {
        Write-Host "[INSTALL] Installing $($tool.Name) ($($tool.Id))..." -ForegroundColor Cyan
        winget install -e --id $tool.Id --accept-package-agreements --accept-source-agreements
    }
}

Write-Host ""
Write-Host "Manual tool checks:" -ForegroundColor Yellow
if (Get-Command flutter -ErrorAction SilentlyContinue) {
    Write-Host "  [OK] Flutter SDK found on PATH." -ForegroundColor Green
} else {
    Write-Host "  [MISSING] Flutter SDK -> Download from https://docs.flutter.dev/install" -ForegroundColor Red
}

$zsignLocal = Join-Path $env:LOCALAPPDATA "winToIOSFlutter\bin\zsign.exe"
if ((Test-Path $zsignLocal) -or (Get-Command zsign -ErrorAction SilentlyContinue)) {
    Write-Host "  [OK] zsign found." -ForegroundColor Green
} else {
    Write-Host "  [MISSING] zsign.exe -> Download from https://github.com/zhlynn/zsign and place at $zsignLocal" -ForegroundColor Red
}

Write-Host ""
Write-Host "Done! Restart PowerShell if PATH changed, then run: winToIOSFlutter doctor" -ForegroundColor Cyan
