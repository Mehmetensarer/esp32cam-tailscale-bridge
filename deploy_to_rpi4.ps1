param(
    [string]$PiUser = "pi",
    [string]$PiHost = "rpi4-espcam.local",
    [string]$RemoteDir = "~/espcam-bridge",
    [ValidateSet("funnel", "serve")]
    [string]$Mode = "funnel"
)

$ErrorActionPreference = "Stop"
$LocalBridgeDir = Join-Path $PSScriptRoot "rpi4_bridge"

if (-not (Test-Path $LocalBridgeDir)) {
    throw "rpi4_bridge klasoru bulunamadi: $LocalBridgeDir"
}

Write-Host "1) RPi 4 uzerinde hedef klasor hazirlaniyor ($PiUser@$PiHost`:$RemoteDir)..." -ForegroundColor Cyan
ssh "$PiUser@$PiHost" "mkdir -p $RemoteDir/templates $RemoteDir/static"

Write-Host "2) Dosyalar SCP ile kopyalaniyor..." -ForegroundColor Cyan
$TopFiles = @(
    "app.py",
    "auth.py",
    "camera_manager.py",
    "config_env.py",
    "requirements.txt",
    ".env.example",
    "espcam-bridge.service",
    "setup_rpi4.sh"
)

foreach ($f in $TopFiles) {
    scp (Join-Path $LocalBridgeDir $f) "$PiUser@$PiHost`:$RemoteDir/$f"
}

$SeedFile = Join-Path $LocalBridgeDir ".env.seed"
if (Test-Path $SeedFile) {
    scp $SeedFile "$PiUser@$PiHost`:$RemoteDir/.env.seed"
}

scp -r (Join-Path $LocalBridgeDir "templates") "$PiUser@$PiHost`:$RemoteDir/"
scp -r (Join-Path $LocalBridgeDir "static") "$PiUser@$PiHost`:$RemoteDir/"

Write-Host "3) Kurulum scripti calistirilabilir yapiliyor..." -ForegroundColor Cyan
ssh "$PiUser@$PiHost" "sed -i 's/\r$//' $RemoteDir/setup_rpi4.sh $RemoteDir/espcam-bridge.service && chmod +x $RemoteDir/setup_rpi4.sh"

Write-Host ""
Write-Host "Dosyalar gonderildi! Simdi RPi 4 uzerinde kurulumu tamamlamak icin su komutu calistirin:" -ForegroundColor Green
Write-Host "  ssh -t $PiUser@$PiHost `"$RemoteDir/setup_rpi4.sh --mode $Mode`"" -ForegroundColor Yellow
