# Stamp a new build number into the Student EA, recompile it in the master
# terminal (portable), and verify the .ex5 actually changed. Run this ON THE
# SERVER after copying the updated .mq5/.mqh sources into the master's
# MQL5\Experts folder.
#
# Usage:
#   C:\skud\final\update-ea.ps1 -Build 8.11
param(
  [string]$Build = '8.11',
  [string]$MasterDir = 'C:\skud\mt5-master'
)

$ErrorActionPreference = 'Stop'

$experts = Join-Path $MasterDir 'MQL5\Experts'
$mq5 = Join-Path $experts 'SkuDTurboStudentEA.mq5'
$mqh = Join-Path $experts 'SkuDTurboStudentCore.mqh'
$ex5 = Join-Path $experts 'SkuDTurboStudentEA.ex5'

foreach ($path in @($mq5, $mqh)) {
    if (-not (Test-Path $path)) { throw "Missing $path - copy the updated source files here first." }
}

# A running master locks the .ex5 and keeps the old build in memory - close it.
Get-CimInstance Win32_Process -Filter "name='terminal64.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($MasterDir, [StringComparison]::OrdinalIgnoreCase) } |
    ForEach-Object {
        Write-Host "Closing master terminal (PID $($_.ProcessId)) so the .ex5 can be replaced."
        Stop-Process -Id $_.ProcessId -Force
    }

# Report every EA copy under the master's MQL5 folder - a duplicate in a
# subfolder would shadow the one we compile.
Write-Host "EA files under $MasterDir\MQL5:"
Get-ChildItem -Path (Join-Path $MasterDir 'MQL5') -Recurse -Filter 'SkuDTurboStudentEA.*' -ErrorAction SilentlyContinue |
    ForEach-Object { Write-Host "  $($_.FullName)  (modified $($_.LastWriteTime))" }

function Read-SourceFile([string]$Path) {
    $bytes = [IO.File]::ReadAllBytes($Path)
    if ($bytes.Length -ge 2 -and $bytes[0] -eq 0xFF -and $bytes[1] -eq 0xFE) {
        return [Text.Encoding]::Unicode.GetString($bytes, 2, $bytes.Length - 2)
    }
    if ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF) {
        return [Text.Encoding]::UTF8.GetString($bytes, 3, $bytes.Length - 3)
    }
    return [Text.Encoding]::UTF8.GetString($bytes)
}

function Write-SourceFile([string]$Path, [string]$Text) {
    [IO.File]::WriteAllText($Path, $Text, [Text.Encoding]::UTF8)
}

# 1. Stamp the banner build number in both source files.
foreach ($path in @($mq5, $mqh)) {
    $text = Read-SourceFile $path
    $updated = $text -replace 'build \d+(\.\d+)? ready', "build $Build ready"
    $updated = $updated -replace '#property version "\d+(\.\d+)?"', ('#property version "{0}"' -f $Build)
    if ($updated -ne $text) {
        Write-SourceFile $path $updated
        Write-Host "Stamped 'build $Build ready' into $(Split-Path $path -Leaf)" -ForegroundColor Green
    } else {
        Write-Host "No 'build X ready' banner found in $(Split-Path $path -Leaf) (already $Build?)." -ForegroundColor DarkGray
    }
}

# 2. Compile with the master's own MetaEditor in portable mode.
$metaEditor = Join-Path $MasterDir 'MetaEditor64.exe'
if (-not (Test-Path $metaEditor)) { throw "MetaEditor64.exe not found in $MasterDir" }
$logPath = Join-Path $experts 'SkuDTurboStudentEA.log'
if (Test-Path $logPath) { Remove-Item $logPath -Force }
& $metaEditor /portable /compile:"$mq5" /log | Out-Null
for ($i = 0; $i -lt 20 -and -not (Test-Path $logPath); $i++) { Start-Sleep -Milliseconds 500 }
if (Test-Path $logPath) {
    $logText = Read-SourceFile $logPath
    ($logText -split "`r?`n" | Select-Object -Last 5) | ForEach-Object { Write-Host "  $_" }
    if ($logText -match '(\d+)\s+errors?' -and [int]$Matches[1] -gt 0) {
        throw "Compile failed with $($Matches[1]) error(s) - see $logPath"
    }
} else {
    Write-Warning "No compile log appeared at $logPath - check MetaEditor manually."
}

# 3. Verify the .ex5 is fresh and the source carries the new build.
if (-not (Test-Path $ex5)) { throw "Compile produced no $ex5" }
$ex5Item = Get-Item $ex5
Write-Host "Compiled: $ex5  (modified $($ex5Item.LastWriteTime))" -ForegroundColor Green
if ($ex5Item.LastWriteTime -lt (Get-Date).AddMinutes(-5)) {
    Write-Warning "The .ex5 timestamp is OLD - the compile did not replace it. Check the log output above."
}
$bannerFound = (Read-SourceFile $mqh) -match "build $([regex]::Escape($Build)) ready"
if ($bannerFound) {
    Write-Host "Source banner check: OK - build $Build ready is present in the core file."
} else {
    Write-Warning "Source banner check: 'build $Build ready' NOT found in the core .mqh."
}

Write-Host ''
Write-Host "Now open the master with:  $MasterDir\terminal64.exe /portable" -ForegroundColor Green
Write-Host "The Experts log must show 'build $Build ready'. Then restart slots (admin Restart button"
Write-Host "or start-bridge.ps1 -RefreshTerminals) - every launch installs this new .ex5 automatically."
