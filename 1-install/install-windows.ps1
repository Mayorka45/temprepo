<#
  recu x BeeSpace: install on Windows 10/11, Docker included, in one command.
  Open PowerShell AS ADMINISTRATOR in this folder, then:

    powershell -ExecutionPolicy Bypass -File .\install-windows.ps1
        API reachable from the network on port 4100 (same settings as the demo)

    powershell -ExecutionPolicy Bypass -File .\install-windows.ps1 -LocalOnly
        API on this machine only (BeeSpace/Tomcat runs on this same server: safest)

    -AllowFrom 10.0.0.25    only that IP may reach port 4100 through the Windows firewall
    -Port 4101              another port than 4100

  What it does: WSL2 -> Docker Desktop -> loads the images -> creates .env (random secrets)
  -> starts the 3 containers -> checks /health. If Windows must reboot for WSL2, it says so,
  reboots, and carries on by itself at the next sign-in.
  Safe to run again: an existing .env (and so the data and the keys) is kept.
  No internet on the server? Put "Docker Desktop Installer.exe" next to this script first.
#>
param(
  [switch]$LocalOnly,
  [string]$AllowFrom = "",
  [int]$Port = 4100
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
Set-Location -LiteralPath $PSScriptRoot

function Say($t)  { Write-Host ""; Write-Host $t -ForegroundColor Cyan }
function Ok($t)   { Write-Host "     $t" }
function Die($t)  { Write-Host ""; Write-Host $t -ForegroundColor Red; exit 1 }
# runs a program quietly and returns its exit code (PowerShell 5.1 must not stop on what it writes to stderr)
function Quiet($exe) {
  $old = $ErrorActionPreference; $ErrorActionPreference = "Continue"
  & $exe @args *> $null; $code = $LASTEXITCODE
  $ErrorActionPreference = $old; return $code
}
# runs a program showing its output; returns its exit code
function Run($exe) {
  $old = $ErrorActionPreference; $ErrorActionPreference = "Continue"
  & $exe @args 2>&1 | ForEach-Object { Write-Host "     $_" }; $code = $LASTEXITCODE
  $ErrorActionPreference = $old; return $code
}

# ---------------------------------------------------------------- 0. checks
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { Die "Run PowerShell as Administrator (right click > Run as administrator), then run this again." }
foreach ($f in "docker-compose.yml", ".env.example", "recu-beespace-images.tar") {
  if (-not (Test-Path -LiteralPath $f)) { Die "Missing $f next to this script: copy the whole 1-install folder." }
}
$build = [Environment]::OSVersion.Version.Build
if ($build -lt 19041) { Die "Windows build $build is too old for Docker (needs Windows 10 version 2004 / build 19041 or newer). Run Windows Update first." }
if ((Get-CimInstance Win32_OperatingSystem).ProductType -ne 1) {
  Write-Host "     Note: this is Windows Server. Docker Desktop is made for Windows 10/11; it usually works on recent Windows Server but is not supported by Docker." -ForegroundColor Yellow
}
$cpu = Get-CimInstance Win32_Processor | Select-Object -First 1
$hyper = (Get-CimInstance Win32_ComputerSystem).HypervisorPresent
if (-not $hyper -and -not $cpu.VirtualizationFirmwareEnabled) {
  Die "CPU virtualization is off. Turn on VT-x / AMD-V in the BIOS (or, if this server is a VM, ask IT to enable nested virtualization), then run this again."
}

$args0 = @()
if ($LocalOnly) { $args0 += "-LocalOnly" }
if ($AllowFrom) { $args0 += "-AllowFrom", $AllowFrom }
if ($Port -ne 4100) { $args0 += "-Port", $Port }

# ---------------------------------------------------------------- 1. WSL2
Say "1/7  WSL2 (needed by Docker)"
$reboot = $false
foreach ($feat in "Microsoft-Windows-Subsystem-Linux", "VirtualMachinePlatform") {
  $state = (Get-WindowsOptionalFeature -Online -FeatureName $feat).State
  if ($state -ne "Enabled") {
    Ok "enabling $feat"
    $r = Enable-WindowsOptionalFeature -Online -FeatureName $feat -All -NoRestart
    if ($r.RestartNeeded) { $reboot = $true }
  } else { Ok "$feat already on" }
}
if ($reboot) {
  $cmd = "powershell.exe -NoExit -ExecutionPolicy Bypass -File `"$PSCommandPath`" " + ($args0 -join " ")
  New-ItemProperty -Path "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\RunOnce" -Name "recu-beespace-install" -Value $cmd -PropertyType String -Force | Out-Null
  Write-Host ""
  Write-Host "Windows must restart to finish WSL2. The install carries on by itself when you sign in again (same admin account)." -ForegroundColor Yellow
  $a = Read-Host "Restart now? (Y/N)"
  if ($a -match "^[YyOo]") { Restart-Computer -Force } else { Write-Host "Restart when you can; the install resumes at the next sign-in."; exit 0 }
}
Quiet wsl.exe --update | Out-Null
Quiet wsl.exe --set-default-version 2 | Out-Null
Ok "WSL2 ready"

# ---------------------------------------------------------------- 2. Docker Desktop
Say "2/7  Docker Desktop"
$dockerExe = Join-Path $env:ProgramFiles "Docker\Docker\Docker Desktop.exe"
$dockerBin = Join-Path $env:ProgramFiles "Docker\Docker\resources\bin"
if (-not (Test-Path -LiteralPath $dockerExe)) {
  $installer = Join-Path $PSScriptRoot "Docker Desktop Installer.exe"
  if (-not (Test-Path -LiteralPath $installer)) {
    $installer = Join-Path $env:TEMP "Docker Desktop Installer.exe"
    Ok "downloading Docker Desktop (about 600 MB)..."
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    try {
      Start-BitsTransfer -Source "https://desktop.docker.com/win/main/amd64/Docker%20Desktop%20Installer.exe" -Destination $installer
    } catch {
      Invoke-WebRequest -UseBasicParsing -Uri "https://desktop.docker.com/win/main/amd64/Docker%20Desktop%20Installer.exe" -OutFile $installer
    }
  }
  Ok "installing (3-5 minutes, no window)..."
  $p = Start-Process -FilePath $installer -ArgumentList "install", "--quiet", "--accept-license", "--backend=wsl-2" -Wait -PassThru
  if ($p.ExitCode -ne 0) { Die "Docker Desktop install failed (code $($p.ExitCode)). Install it by hand from docker.com, then run this again." }
  Ok "installed"
} else { Ok "already installed" }
try { Add-LocalGroupMember -Group "docker-users" -Member "$env:USERDOMAIN\$env:USERNAME" -ErrorAction Stop; Ok "$env:USERNAME added to docker-users" } catch { }
# start Docker Desktop at every sign-in of this account (the containers then restart by themselves)
New-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run" -Name "Docker Desktop" -Value "`"$dockerExe`"" -PropertyType String -Force | Out-Null
Ok "starts at sign-in"
if (($env:Path -split ";") -notcontains $dockerBin) { $env:Path = "$dockerBin;$env:Path" }

# ---------------------------------------------------------------- 3. wait for Docker
Say "3/7  Starting Docker (first start: 1-3 minutes)"
function DockerUp { return ((Quiet docker.exe info) -eq 0) }
if (-not (DockerUp)) {
  Start-Process -FilePath $dockerExe
  $t = 0
  while (-not (DockerUp)) {
    Start-Sleep -Seconds 5; $t += 5
    if ($t -ge 300) { Die "Docker didn't start in 5 minutes. Open Docker Desktop, accept what it asks, wait for 'Engine running', then run this again." }
  }
}
if ((Quiet docker.exe compose version) -ne 0) { Die "docker compose is missing: update Docker Desktop." }
Ok "Docker running"

# ---------------------------------------------------------------- 4. images
Say "4/7  Loading the images (1-2 minutes)"
if ((Run docker.exe load -i recu-beespace-images.tar) -ne 0) { Die "docker load failed." }

# ---------------------------------------------------------------- 5. .env
Say "5/7  Settings (.env)"
function Secret {
  $b = New-Object byte[] 32
  [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
  return ([Convert]::ToBase64String($b)).Replace("+", "-").Replace("/", "_").TrimEnd("=")
}
$utf8 = New-Object Text.UTF8Encoding($false)
if (Test-Path -LiteralPath ".env") {
  $envText = [IO.File]::ReadAllText((Join-Path $PSScriptRoot ".env"))
  Ok ".env already exists: secrets kept"
} else {
  $envText = [IO.File]::ReadAllText((Join-Path $PSScriptRoot ".env.example"))
  $envText = $envText -replace "(?m)^POSTGRES_PASSWORD=.*$", "POSTGRES_PASSWORD=$(Secret)"
  $envText = $envText -replace "(?m)^MUNISYS_SIGNING_MASTER=.*$", "MUNISYS_SIGNING_MASTER=$(Secret)"
  Ok ".env created with 2 new random secrets. Keep a copy of it with your backups."
}
$bind = if ($LocalOnly) { "127.0.0.1" } else { "0.0.0.0" }
foreach ($kv in @(@("API_BIND", $bind), @("API_PORT", "$Port"))) {
  if ($envText -match "(?m)^$($kv[0])=") { $envText = $envText -replace "(?m)^$($kv[0])=.*$", "$($kv[0])=$($kv[1])" }
  else { $envText = $envText.TrimEnd() + "`n$($kv[0])=$($kv[1])`n" }
}
$envText = $envText -replace "`r`n", "`n"
[IO.File]::WriteAllText((Join-Path $PSScriptRoot ".env"), $envText, $utf8)
Quiet icacls.exe ".env" /inheritance:r /grant:r "*S-1-5-32-544:F" "*S-1-5-18:F" "$env:USERDOMAIN\$env:USERNAME`:F" | Out-Null
Ok "API_BIND=$bind  API_PORT=$Port  (limits: 10 images, 8 MB each, 30 calls/min)"

# ---------------------------------------------------------------- 6. firewall + start
Say "6/7  Starting the containers (the first start takes about a minute)"
if (-not $LocalOnly) {
  $rule = "recu-beespace API $Port"
  Get-NetFirewallRule -DisplayName $rule -ErrorAction SilentlyContinue | Remove-NetFirewallRule
  $remote = if ($AllowFrom) { $AllowFrom } else { "Any" }
  New-NetFirewallRule -DisplayName $rule -Direction Inbound -Protocol TCP -LocalPort $Port -RemoteAddress $remote -Action Allow -Profile Any | Out-Null
  Ok "firewall: TCP $Port open to $remote"
}
Remove-Item Env:API_BIND, Env:API_PORT -ErrorAction SilentlyContinue
if ((Run docker.exe compose up -d --wait) -ne 0) { Die "Start failed: see  docker compose logs api ocr db" }

# ---------------------------------------------------------------- 7. check
Say "7/7  Checking"
$health = $null
for ($i = 0; $i -lt 12 -and -not $health; $i++) {
  try { $health = (Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$Port/beespace/v1/health" -TimeoutSec 5).Content } catch { Start-Sleep -Seconds 5 }
}
Ok "$health"
if ($health -notmatch '"ok":true') { Die "Not healthy yet: see  docker compose logs api ocr" }

if ($LocalOnly) {
  $url = "http://127.0.0.1:$Port/beespace/v1"
} else {
  $ips = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -notmatch "^(127\.|169\.254\.|172\.(1[6-9]|2\d|3[01])\.)" }).IPAddress
  $url = ($ips | ForEach-Object { "http://${_}:$Port/beespace/v1" }) -join "   or   "
  $url += "   (or http://127.0.0.1:$Port/beespace/v1 from this machine)"
}
Write-Host ""
Write-Host "Installed. The API: $url" -ForegroundColor Green
Write-Host @"

Last step: BeeSpace's key (printed ONCE: give the key and the secret to BeeSpace's developer, securely):

  docker compose exec api node keys.mjs create "BeeSpace production"

Then in BeeSpace (application.properties): recu.api.url / recu.api.key / recu.api.signing-secret, and restart Tomcat.
Note: Docker Desktop runs when this Windows account is signed in. After a server reboot, sign in once
(or set up automatic sign-in) so the API comes back.
"@
