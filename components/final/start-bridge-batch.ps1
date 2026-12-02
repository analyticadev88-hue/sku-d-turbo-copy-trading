# Start the bridge in batch bring-up mode: only the first batch of managed
# terminals is launched at boot; press Enter in the bridge window to launch
# the next batch once the current one has been reviewed.
#
# Modes:
#   .\start-bridge-batch.ps1                     # batches of 10, oldest accounts first
#   .\start-bridge-batch.ps1 -BatchSize 5        # smaller batches
#   .\start-bridge-batch.ps1 -Reverse            # batches of 10, newest accounts first
#   .\start-bridge-batch.ps1 -ReverseAll         # ALL missing terminals in one pass, newest first
#   .\start-bridge-batch.ps1 -Single             # prompt for one MT5 login, launch only it
#   .\start-bridge-batch.ps1 -Single -Login 123456
#   .\start-bridge-batch.ps1 -Pause              # prompt for one MT5 login, stop + skip it
#   .\start-bridge-batch.ps1 -Pause -Login 123456
#
# -Pause stops that account's terminal and marks it paused: future bring-ups
# skip it, no copies are queued for it, and the funds rotation re-checks it
# automatically (a deposit brings it back on its own).
#
# -Single goes through the already-running bridge when there is one, so one
# account can be launched without restarting the bridge or touching other
# terminals. With no bridge running it boots the bridge in single-launch mode
# (nothing starts automatically) and keeps prompting for logins in the bridge
# window. Unknown or deactivated logins are refused.
param(
  [int]$BatchSize = 10,
  [switch]$Reverse,
  [switch]$ReverseAll,
  [switch]$Single,
  [switch]$Pause,
  [string]$Login
)

$ErrorActionPreference = 'Stop'

if (($Reverse -or $ReverseAll -or $Pause) -and $Single) {
    throw 'Choose either -Single, -Pause, or a batch mode, not a combination.'
}
if ($Reverse -and $ReverseAll) {
    throw 'Choose either -Reverse (batches) or -ReverseAll (everything at once), not both.'
}
if ($Pause -and ($Reverse -or $ReverseAll)) {
    throw 'Choose either -Pause or a batch mode, not both.'
}

if ($Pause) {
    if (-not $Login) {
        $Login = Read-Host 'MT5 login to pause'
    }
    $Login = $Login.Trim()
    if ($Login -notmatch '^\d{4,20}$') {
        throw 'Enter a valid MT5 login (4-20 digits).'
    }
    $secretsPath = Join-Path (Join-Path $env:ProgramData 'SkuD') 'bridge-key.dpapi'
    if (-not (Test-Path $secretsPath)) {
        throw "Saved bridge key not found at $secretsPath. Start the bridge once with start-bridge.ps1 first."
    }
    $secure = ConvertTo-SecureString -String ((Get-Content -Raw -Path $secretsPath).Trim())
    $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try {
        $bridgeKey = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
    }
    $port = if ($env:SKUD_PORT) { $env:SKUD_PORT } else { '8765' }
    try {
        $null = Invoke-RestMethod -Method Post `
            -Uri "http://127.0.0.1:$port/v1/accounts/$Login/pause" `
            -Headers @{ Authorization = "Bearer $bridgeKey" } `
            -TimeoutSec 30
        Write-Host "Paused ${Login}: terminal stopped, skipped by future bring-ups, no copies queued." -ForegroundColor Green
        Write-Host 'The funds rotation re-checks it automatically; a deposit or -Single -Login brings it back.'
    } catch {
        if ($_.Exception.Response) {
            $detail = $_.ErrorDetails.Message
            try {
                $parsed = $detail | ConvertFrom-Json
                $detail = if ($parsed.error) { $parsed.error } else { $detail }
            } catch {}
            throw "Bridge refused to pause ${Login}: $detail"
        }
        throw "Could not reach the bridge on 127.0.0.1:$port. Is it running? $($_.Exception.Message)"
    }
    return
}

if ($ReverseAll) {
    # Reconcile-on-boot launches every missing active terminal in one pass;
    # SKUD_BOOT_ORDER makes that pass newest-first.
    $env:SKUD_BOOT_ORDER = 'desc'
    $env:SKUD_BOOT_BATCH_SIZE = '0'
    & $PSScriptRoot\start-bridge.ps1 @args
    return
}

if (-not $Single) {
    $env:SKUD_BOOT_BATCH_SIZE = [string]$BatchSize
    if ($Reverse) { $env:SKUD_BOOT_ORDER = 'desc' }
    & $PSScriptRoot\start-bridge.ps1 @args
    return
}

# --- Single-launch mode ---
if (-not $Login) {
    $Login = Read-Host 'MT5 login to launch'
}
$Login = $Login.Trim()
if ($Login -notmatch '^\d{4,20}$') {
    throw 'Enter a valid MT5 login (4-20 digits).'
}

$port = if ($env:SKUD_PORT) { $env:SKUD_PORT } else { '8765' }
$secretsPath = Join-Path (Join-Path $env:ProgramData 'SkuD') 'bridge-key.dpapi'
if (Test-Path $secretsPath) {
    $secure = ConvertTo-SecureString -String ((Get-Content -Raw -Path $secretsPath).Trim())
    $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try {
        $bridgeKey = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
    }
    try {
        $result = Invoke-RestMethod -Method Post `
            -Uri "http://127.0.0.1:$port/v1/accounts/$Login/launch" `
            -Headers @{ Authorization = "Bearer $bridgeKey" } `
            -TimeoutSec 30
        if ($result.launched) {
            Write-Host "Terminal launch requested for ${Login}: $($result.message)" -ForegroundColor Green
            Write-Host 'Watch the admin Connected tab for the terminal process, EA heartbeat, and broker login.'
        } else {
            Write-Host "The bridge could not launch ${Login}: $($result.message)" -ForegroundColor Red
        }
        return
    } catch {
        if ($_.Exception.Response) {
            # A running bridge refused the launch (unknown or deactivated login).
            $detail = $_.ErrorDetails.Message
            try {
                $parsed = $detail | ConvertFrom-Json
                $detail = if ($parsed.error) { $parsed.error } elseif ($parsed.message) { $parsed.message } else { $detail }
            } catch {}
            throw "Bridge refused the launch of ${Login}: $detail"
        }
        Write-Host 'No bridge is listening; starting one in single-launch mode.' -ForegroundColor DarkGray
    }
}

$env:SKUD_BOOT_SINGLE = '1'
$env:SKUD_BOOT_SINGLE_LOGIN = $Login
$env:SKUD_BOOT_BATCH_SIZE = '0'
& $PSScriptRoot\start-bridge.ps1 @args
