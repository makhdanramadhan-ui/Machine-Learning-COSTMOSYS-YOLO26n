param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("right", "left")]
    [string]$Target,

    [Parameter(Mandatory = $true)]
    [string]$BinPath,

    [switch]$Local,
    [string]$BarnHost = "100.65.15.86",
    [string]$BarnUser = "My Work",
    [string]$SshKey = "C:\Users\LyNx\.ssh\id_ed25519_msi",
    [string]$RemoteDir = "C:\COSTMOSYS",
    [string]$EspIp = "",
    [int]$LanPort = 8091
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $BinPath -PathType Leaf)) {
    Write-Error "File .bin tidak ditemukan: $BinPath"
    exit 1
}

$ResolvedBin = (Resolve-Path -LiteralPath $BinPath).Path
$FileInfo = Get-Item -LiteralPath $ResolvedBin
if ($FileInfo.Length -lt 65536 -or $FileInfo.Length -gt 2097152) {
    Write-Error "Ukuran file tidak valid ($($FileInfo.Length) byte). Harus antara 64 KB dan 2 MB."
    exit 1
}

$FirstByte = [System.IO.File]::ReadAllBytes($ResolvedBin)[0]
if ($FirstByte -ne 0xE9) {
    Write-Error ("Header file bukan binary ESP32 (byte pertama 0x{0:X2}, seharusnya 0xE9)." -f $FirstByte)
    exit 1
}

if ($Local -or ($env:COMPUTERNAME -eq "DESKTOP-STBES5Q")) {
    $PyExe = Join-Path $RemoteDir ".venv\Scripts\python.exe"
    $BridgePy = Join-Path $RemoteDir "ota_bridge.py"
    if (-not (Test-Path $BridgePy)) {
        $BridgePy = Join-Path (Split-Path -Parent $PSScriptRoot) "runtime\ota_bridge.py"
    }
    $ArgsList = @($BridgePy, "--target", $Target, "--bin", $ResolvedBin, "--lan-port", "$LanPort")
    if ($EspIp) { $ArgsList += @("--esp-ip", $EspIp) }
    & $PyExe @ArgsList
    exit $LASTEXITCODE
}

$SshTarget = "$BarnUser@$BarnHost"
$SshOpts = @("-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "IdentitiesOnly=yes", "-i", $SshKey)
$RemoteTmp = "$RemoteDir\tmp\ota-$Target-$(Get-Date -Format 'yyyyMMdd-HHmmss').bin"

& scp @SshOpts $ResolvedBin "${SshTarget}:$RemoteTmp"
if ($LASTEXITCODE -ne 0) {
    Write-Error "Gagal menyalin .bin ke PC kandang."
    exit $LASTEXITCODE
}

$EspIpArg = if ($EspIp) { " --esp-ip '$EspIp'" } else { "" }
$RemoteCmd = "& '$RemoteDir\.venv\Scripts\python.exe' '$RemoteDir\ota_bridge.py' --target $Target --bin '$RemoteTmp' --lan-port $LanPort$EspIpArg; `$ec = `$LASTEXITCODE; Remove-Item -LiteralPath '$RemoteTmp' -Force -ErrorAction SilentlyContinue; exit `$ec"
$Encoded = [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes($RemoteCmd))
& ssh @SshOpts $SshTarget "powershell.exe -NoProfile -NonInteractive -EncodedCommand $Encoded"
exit $LASTEXITCODE
