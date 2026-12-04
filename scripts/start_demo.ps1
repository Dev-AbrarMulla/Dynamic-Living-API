<#
Starts the demo backend in two new windows:
  - the fake maps provider ("Google Maps")  on http://localhost:9000
  - the Living API proxy                     on http://localhost:8000
Run from anywhere, after the .venv exists (see "Getting started" in README.md):

  .\scripts\start_demo.ps1                 # rule engine: no key, instant, never rate-limited
  .\scripts\start_demo.ps1 -Engine gemini  # hybrid with Gemini: key from .env (or $env:GEMINI_API_KEY)
  .\scripts\start_demo.ps1 -Engine gemini -ModelOnly    # Gemini for every change (default: rules first)
  .\scripts\start_demo.ps1 -Fresh          # forget fixes saved by earlier runs (deletes demo.db and patches\)
  .\scripts\start_demo.ps1 -ReviewBelow 0.8   # hold fixes under 0.8 confidence until you approve them

Close the two windows to stop the servers.
#>
param(
    [ValidateSet("heuristic", "gemini")] [string]$Engine = "heuristic",
    [string]$Token = "dev",
    [string]$Origins = "http://localhost:5173,http://127.0.0.1:5173,http://localhost:5500,http://127.0.0.1:5500,http://localhost:3000",
    [switch]$Fresh,
    [switch]$ModelOnly,
    [ValidateRange(0, 1)] [double]$ReviewBelow = 0,
    [switch]$PrintOnly
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot

$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { $py = Join-Path $root ".venv/bin/python" }      # macOS / Linux
if (-not (Test-Path $py)) {
    Write-Host "No .venv found in $root. Create it first:  python -m venv .venv  then  pip install -r requirements.txt"
    exit 1
}
$envFile = Join-Path $root ".env"
$keyInFile = (Test-Path $envFile) -and (Select-String -Path $envFile -Pattern '^\s*GEMINI_API_KEY\s*=\s*\S' -Quiet)
if ($Engine -eq "gemini" -and -not $env:GEMINI_API_KEY -and -not $keyInFile) {
    Write-Host "Engine gemini needs GEMINI_API_KEY in the .env file (or in this window: `$env:GEMINI_API_KEY = `"...`")"
    exit 1
}
$db = Join-Path $root "demo.db"
if ($Fresh -and (Test-Path $db)) { Remove-Item $db; Write-Host "Removed demo.db (saved fixes forgotten)" }
$patches = Join-Path $root "patches"
if ($Fresh -and (Test-Path $patches)) { Remove-Item $patches -Recurse; Write-Host "Removed patches\ (generated fix files)" }

$upCmd = "Set-Location '$root'; & '$py' -m uvicorn upstream.mock_maps:app --port 9000"
$pxCmd = "Set-Location '$root'; " +
         "`$env:HEALER_ADMIN_TOKEN='$Token'; `$env:HEALER_ALLOW_HTTP='1'; `$env:HEALER_ALLOW_PRIVATE='1'; " +
         "`$env:HEALER_DB='$db'; `$env:HEALER_ENGINE='$Engine'; `$env:HEALER_CORS_ORIGINS='$Origins'; " +
         "`$env:HEALER_RULES_FIRST='$(if ($ModelOnly) { '0' } else { '1' })'; " +
         "`$env:HEALER_APPROVAL_BELOW='$($ReviewBelow.ToString([Globalization.CultureInfo]::InvariantCulture))'; " +
         "& '$py' -m uvicorn healer.proxy:app --port 8000"

if ($PrintOnly) { $upCmd; $pxCmd; exit 0 }

$shell = "powershell"
if ($IsLinux -or $IsMacOS) { $shell = "pwsh" }
# The key comes from .env (read by the proxy) or this window's environment; never from a command line.
Start-Process $shell -ArgumentList "-NoExit", "-Command", $upCmd
Start-Process $shell -ArgumentList "-NoExit", "-Command", $pxCmd

Write-Host ""
Write-Host "Starting... give it 5 seconds, then check:"
Write-Host "  provider  http://localhost:9000/admin/drift"
Write-Host "  proxy     http://localhost:8000/health/live"
Write-Host "  admin token for the demo UI: $Token   (engine: $Engine$(if ($Engine -ne 'heuristic') { if ($ModelOnly) { ', model only' } else { ', rules first' } })$(if ($ReviewBelow -gt 0) { ", human review below $ReviewBelow" }))"
