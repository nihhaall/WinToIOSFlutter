<#
.SYNOPSIS
    Installs missing Windows prerequisites for WinToIOSFlutter (skips tools already installed).
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\setup.ps1
    powershell -ExecutionPolicy Bypass -File .\setup.ps1 -CheckOnly
    powershell -ExecutionPolicy Bypass -File .\setup.ps1 -SkipDocker
#>
param(
    [switch]$SkipDocker,
    [switch]$CheckOnly
)

$ErrorActionPreference = "Continue"

function Test-RealPython311Plus {
    $candidates = @()
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -notlike "*\Microsoft\WindowsApps\*") {
        $candidates += $cmd.Source
    }
    $localDirs = @(
        "$env:LocalAppData\Python\bin\python.exe"
    ) + (Get-ChildItem "$env:LocalAppData\Programs\Python\Python3*\python.exe" -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FullName)
    foreach ($p in $localDirs) {
        if ($p -and (Test-Path $p)) { $candidates += $p }
    }
    foreach ($exe in ($candidates | Select-Object -Unique)) {
        $ver = & $exe --version 2>&1
        if ($ver -match "Python\s+3\.(\d+)" -and [int]$Matches[1] -ge 11) {
            return $true
        }
    }
    foreach ($id in @("Python.Python.3.11", "Python.Python.3.12", "Python.Python.3.13")) {
        winget list -e --id $id *> $null
        if ($LASTEXITCODE -eq 0) { return $true }
    }
    return $false
}

function Test-AppleUsbDriver {
    if (Get-Service "Apple Mobile Device Service" -ErrorAction SilentlyContinue) { return $true }
    if (Get-AppxPackage "*AppleDevices*" -ErrorAction SilentlyContinue) { return $true }
    if (Test-Path "$env:CommonProgramFiles\Apple\Mobile Device Support") { return $true }
    if (Test-Path "${env:CommonProgramFiles(x86)}\Apple\Mobile Device Support") { return $true }
    try {
        $tcp = New-Object System.Net.Sockets.TcpClient
        $iar = $tcp.BeginConnect("127.0.0.1", 27015, $null, $null)
        if ($iar.AsyncWaitHandle.WaitOne(250, $false) -and $tcp.Connected) {
            $tcp.Close()
            return $true
        }
        $tcp.Close()
    } catch {}
    winget list -e --id "9NP83LWLPZ9K" *> $null
    if ($LASTEXITCODE -eq 0) { return $true }
    return $false
}

function Test-ToolInstalled {
    param(
        [string]$CmdName,
        [string]$WingetId,
        [string[]]$ExtraPaths = @()
    )
    if ($CmdName) {
        $cmd = Get-Command $CmdName -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -notlike "*\Microsoft\WindowsApps\*") { return $true }
    }
    foreach ($p in $ExtraPaths) {
        if ($p -and (Test-Path $p)) { return $true }
    }
    winget list -e --id $WingetId *> $null
    return ($LASTEXITCODE -eq 0)
}

if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
    Write-Error "winget was not found. Install 'App Installer' from Microsoft Store and retry."
    exit 1
}

$checks = @(
    @{ Name = "Python 3.11+";          Id = "Python.Python.3.12";   Installed = (Test-RealPython311Plus) },
    @{ Name = "Git for Windows";      Id = "Git.Git";              Installed = (Test-ToolInstalled -CmdName "git" -WingetId "Git.Git" -ExtraPaths @("$env:ProgramFiles\Git\cmd\git.exe")) },
    @{ Name = "GitHub CLI (gh)";      Id = "GitHub.cli";           Installed = (Test-ToolInstalled -CmdName "gh" -WingetId "GitHub.cli" -ExtraPaths @("$env:ProgramFiles\GitHub CLI\gh.exe")) },
    @{ Name = "Apple USB Driver";     Id = "Apple.iTunes";         Installed = (Test-AppleUsbDriver) },
    @{ Name = "uv (Python CLI tool)"; Id = "astral-sh.uv";         Installed = (Test-ToolInstalled -CmdName "uv" -WingetId "astral-sh.uv" -ExtraPaths @("$env:USERPROFILE\.local\bin\uv.exe")) }
)

if (-not $SkipDocker) {
    $checks += @{
        Name      = "Docker Desktop (Free Apple ID)"
        Id        = "Docker.DockerDesktop"
        Installed = (Test-ToolInstalled -CmdName "docker" -WingetId "Docker.DockerDesktop" -ExtraPaths @("$env:ProgramFiles\Docker\Docker\Docker Desktop.exe"))
    }
}

foreach ($item in $checks) {
    if ($item.Installed) {
        Write-Host "[SKIP] $($item.Name) is already installed." -ForegroundColor Green
    } elseif ($CheckOnly) {
        Write-Host "[MISSING] $($item.Name) (would install $($item.Id))" -ForegroundColor Yellow
    } else {
        Write-Host "[INSTALL] Installing $($item.Name) ($($item.Id))..." -ForegroundColor Cyan
        if ($item.Id -eq "Apple.iTunes") {
            # winget's default iTunes install skips AppleMobileDeviceSupport64.msi;
            # remove any broken iTunes-only install and run Apple's standalone installer interactively.
            winget list -e --id $item.Id *> $null
            if ($LASTEXITCODE -eq 0) {
                Write-Host "[INFO] Removing iTunes install that lacks Apple Mobile Device Service (accept UAC prompt if shown)..." -ForegroundColor Yellow
                winget uninstall -e --id $item.Id --interactive *> $null
            }
            $itunesExe = Join-Path $env:TEMP "iTunes64Setup.exe"
            try {
                Write-Host "[INFO] Downloading official Apple iTunes installer (includes Apple Mobile Device Service)..." -ForegroundColor Cyan
                if (Get-Command curl.exe -ErrorAction SilentlyContinue) {
                    curl.exe -L -o $itunesExe "https://www.apple.com/itunes/download/win64"
                    if ($LASTEXITCODE -ne 0) { throw "curl.exe exited with $LASTEXITCODE" }
                } else {
                    $prevProgress = $ProgressPreference
                    $ProgressPreference = "SilentlyContinue"
                    try {
                        Invoke-WebRequest -Uri "https://www.apple.com/itunes/download/win64" -OutFile $itunesExe -UseBasicParsing
                    } finally {
                        $ProgressPreference = $prevProgress
                    }
                }
                Write-Host "[INFO] Complete the iTunes installer wizard, then close iTunes if it opens." -ForegroundColor Cyan
                Start-Process -FilePath $itunesExe -Wait
            } catch {
                Write-Warning "Direct iTunes download failed ($_); falling back to winget interactive install..."
                winget install -e --id $item.Id --interactive --force --accept-package-agreements --accept-source-agreements
            } finally {
                Remove-Item $itunesExe -Force -ErrorAction SilentlyContinue
            }
            if (-not (Test-AppleUsbDriver)) {
                Write-Warning "Apple Mobile Device Service is still missing. Run https://www.apple.com/itunes/download/win64 manually, then restart Windows if prompted."
            }
        } else {
            winget install -e --id $item.Id --accept-package-agreements --accept-source-agreements
        }
    }
}

$binDir = Join-Path $env:LOCALAPPDATA "winToIOSFlutter\bin"
$zsignLocal = Join-Path $binDir "zsign.exe"
$rcodesignLocal = Join-Path $binDir "rcodesign.exe"
if ((Test-Path $zsignLocal) -or (Get-Command zsign -ErrorAction SilentlyContinue)) {
    Write-Host "[SKIP] zsign is already installed." -ForegroundColor Green
} elseif ((Test-Path $rcodesignLocal) -or (Get-Command rcodesign -ErrorAction SilentlyContinue)) {
    Write-Host "[SKIP] rcodesign is already installed." -ForegroundColor Green
} elseif ($CheckOnly) {
    Write-Host "[MISSING] IPA Signer (would download rcodesign.exe to $rcodesignLocal)" -ForegroundColor Yellow
} else {
    Write-Host "[INSTALL] Downloading rcodesign.exe (Apple code signer)..." -ForegroundColor Cyan
    try {
        $rel = Invoke-RestMethod -Uri "https://api.github.com/repos/indygreg/apple-platform-rs/releases/latest" -Headers @{ "User-Agent" = "winToIOSFlutter-setup" }
        $asset = $rel.assets | Where-Object { $_.name -like "*x86_64-pc-windows-msvc.zip" } | Select-Object -First 1
        if (-not $asset) { throw "Windows release asset not found." }
        $tmpZip = Join-Path $env:TEMP $asset.name
        $tmpDir = Join-Path $env:TEMP ("rcodesign_" + [guid]::NewGuid().ToString("N"))
        Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $tmpZip -UseBasicParsing
        Expand-Archive -Path $tmpZip -DestinationPath $tmpDir -Force
        $exe = Get-ChildItem -Path $tmpDir -Recurse -Filter "rcodesign.exe" | Select-Object -First 1
        if (-not $exe) { throw "rcodesign.exe not found inside archive." }
        New-Item -ItemType Directory -Path $binDir -Force | Out-Null
        Copy-Item -Path $exe.FullName -Destination $rcodesignLocal -Force
        Remove-Item $tmpZip, $tmpDir -Recurse -Force -ErrorAction SilentlyContinue
        Write-Host "[OK] Installed rcodesign.exe to $rcodesignLocal" -ForegroundColor Green
    } catch {
        Write-Warning "Auto-download of rcodesign.exe failed: $_. Download zsign.exe from https://github.com/zhlynn/zsign and place at $zsignLocal"
    }
}

Write-Host ""
Write-Host "Manual tool checks:" -ForegroundColor Yellow
if (Get-Command flutter -ErrorAction SilentlyContinue) {
    Write-Host "  [OK] Flutter SDK found on PATH." -ForegroundColor Green
} else {
    Write-Host "  [MISSING] Flutter SDK -> Download from https://docs.flutter.dev/install" -ForegroundColor Red
}

Write-Host ""
Write-Host "Restart checklist:" -ForegroundColor Yellow
Write-Host "  - Restart PowerShell (close and reopen) so PATH changes take effect." -ForegroundColor Gray
Write-Host "  - Restart Windows if Docker Desktop / WSL / Virtual Machine Platform or Apple USB Driver prompts for a reboot." -ForegroundColor Gray
Write-Host ""
Write-Host "Next: run 'winToIOSFlutter doctor' in a restarted PowerShell window." -ForegroundColor Cyan
