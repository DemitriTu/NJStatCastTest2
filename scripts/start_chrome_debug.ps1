# Start Chrome with remote debugging so the scraper can attach (NJ_CHROME_CDP).
#
# Chrome 136+ silently IGNORES --remote-debugging-port on the default profile.
# This script uses a separate user-data-dir so CDP actually opens.
# You must sign into NJ.com once in THIS Chrome window (it is not your normal profile).
#
# Usage:
#   1) Close ALL Chrome windows (including tray) if the script says so.
#   2) powershell -ExecutionPolicy Bypass -File scripts/start_chrome_debug.ps1
#   3) Sign into highschoolsports.nj.com; open standings until teams show.
#   4) In another terminal:
#        $env:NJ_CHROME_CDP="http://127.0.0.1:9333"
#        py -3 scripts/run_nightly_basketball.py --season 2025-2026 --skip-upload

$ErrorActionPreference = "Stop"
$port = 9333
if ($env:NJ_CHROME_CDP_PORT) {
    $port = [int]$env:NJ_CHROME_CDP_PORT
}

$chromeCandidates = @(
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
)
$chrome = $chromeCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $chrome) {
    Write-Error "Chrome not found. Install Google Chrome or edit this script with the chrome.exe path."
}

# Non-default profile required since Chrome 136 for remote debugging.
$userDataDir = Join-Path $env:LOCALAPPDATA "NJStatCastChromeDebug"
New-Item -ItemType Directory -Force -Path $userDataDir | Out-Null

# Only the debug-profile Chrome must be stopped; normal Chrome can stay open.
$debugChrome = Get-CimInstance Win32_Process -Filter "Name='chrome.exe'" |
    Where-Object { $_.CommandLine -and $_.CommandLine -like "*NJStatCastChromeDebug*" }
if ($debugChrome) {
    Write-Host "Stopping previous NJStatCast debug Chrome..."
    $debugChrome | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 1
}

$listener = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
if ($listener) {
    $owner = Get-Process -Id $listener.OwningProcess -ErrorAction SilentlyContinue
    Write-Error ("Port $port is already in use by $($owner.ProcessName) (pid $($listener.OwningProcess)). " +
        "Set `$env:NJ_CHROME_CDP_PORT to another free port, or stop that process.")
}

Write-Host "Starting Chrome with --remote-debugging-port=$port"
Write-Host "Profile: $userDataDir"
Write-Host "1) Sign into highschoolsports.nj.com (this is a separate Chrome profile)"
Write-Host "2) Open a 2025-2026 standings page and confirm teams are visible"
Write-Host "3) In another terminal:"
Write-Host "   `$env:NJ_CHROME_CDP=`"http://127.0.0.1:$port`""
Write-Host "   `$env:NJ_SCHEDULE_WORKERS=`"1`""
Write-Host "   `$env:NJ_PLAYER_WORKERS=`"1`""
Write-Host "   py -3 scripts/run_nightly_basketball.py --season 2025-2026 --skip-upload"

Start-Process -FilePath $chrome -ArgumentList @(
    "--remote-debugging-port=$port",
    "--remote-allow-origins=*",
    "--user-data-dir=$userDataDir",
    "https://highschoolsports.nj.com/boysbasketball/standings/season/2025-2026?conference=GMC"
)

$ok = $false
for ($i = 0; $i -lt 15; $i++) {
    Start-Sleep -Seconds 1
    try {
        $ver = Invoke-RestMethod -Uri "http://127.0.0.1:$port/json/version" -TimeoutSec 2
        Write-Host "CDP OK: $($ver.Browser)"
        if ($ver.Browser -notmatch 'Chrome/') {
            Write-Warning "Expected Google Chrome on this port, got: $($ver.Browser)"
        } else {
            $ok = $true
        }
        break
    } catch {
        # keep waiting
    }
}
if (-not $ok) {
    Write-Error "Chrome started but CDP http://127.0.0.1:$port never responded. Check that the window opened and retry."
}
