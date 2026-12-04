<#
Starts the whole demo in three new windows, then opens the demo page in your browser:
  - the fake maps provider ("Google Maps")  on http://localhost:9000
  - the Living API proxy                     on http://localhost:8000
  - the demo page (frontend\)                on http://localhost:5500
Run from anywhere, after the .venv exists (see "Getting started" in README.md):

  .\scripts\start_demo.ps1                 # rule engine: no key, instant, never rate-limited
  .\scripts\start_demo.ps1 -Engine gemini  # hybrid with Gemini: key from .env (or $env:GEMINI_API_KEY)
  .\scripts\start_demo.ps1 -Engine gemini -ModelOnly    # Gemini for every change (default: rules first)
  .\scripts\start_demo.ps1 -Fresh          # forget fixes saved by earlier runs (deletes demo.db and patches\)
  .\scripts\start_demo.ps1 -ReviewBelow 0.85  # hold fixes under 0.85 confidence until you approve them
  .\scripts\start_demo.ps1 -NoPage         # servers only (no demo page, no browser)
  .\scripts\start_demo.ps1 -PrRepo you/careem-backend-demo   # also open a GitHub pull request for every fix
                                          # (needs the GitHub CLI: winget install GitHub.cli, then gh auth login)

Close the three windows to stop everything.
#>
param(
    [ValidateSet("heuristic", "gemini")] [string]$Engine = "heuristic",
    [string]$Token = "dev",
    [string]$Origins = "http://localhost:5173,http://127.0.0.1:5173,http://localhost:5500,http://127.0.0.1:5500,http://localhost:3000",
    [switch]$Fresh,
    [switch]$ModelOnly,
    [ValidateRange(0, 1)] [double]$ReviewBelow = 0,
    [switch]$NoPage,
    [string]$PrRepo = "",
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
function Test-Up([string]$url) {
    try { Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 1 | Out-Null; return $true } catch { return $false }
}
if (-not $PrintOnly) {
    # Old windows still open: their servers hold the ports, and a "fresh" proxy would learn from a broken provider.
    $busy = @()
    if (Test-Up "http://localhost:9000/admin/drift") { $busy += "provider (9000)" }
    if (Test-Up "http://localhost:8000/health/live") { $busy += "proxy (8000)" }
    if (-not $NoPage -and (Test-Up "http://localhost:5500/")) { $busy += "demo page (5500)" }
    if ($busy.Count) {
        Write-Host "Already running: $($busy -join ', '). Close those windows first, then run this again."
        exit 1
    }
}

$prDir = Join-Path $root ".pr-workdir"
if ($PrRepo) {
    if ($PrRepo -notmatch '^[\w.-]+/[\w.-]+$') { Write-Host "-PrRepo must look like owner/name"; exit 1 }
    if (-not (Get-Command gh -ErrorAction SilentlyContinue)) {
        Write-Host "Pull requests need the GitHub CLI: winget install GitHub.cli   then   gh auth login"; exit 1
    }
    $ErrorActionPreference = "Continue"      # git/gh write progress to stderr; Windows PowerShell 5.1 would throw
    gh auth status *> $null
    if ($LASTEXITCODE -ne 0) { Write-Host "Run  gh auth login  first."; exit 1 }
    if (-not $PrintOnly) {
        $remote = if (Test-Path (Join-Path $prDir ".git")) { git -C $prDir remote get-url origin 2> $null } else { "" }
        if ($remote -and $remote -notmatch [regex]::Escape($PrRepo)) { Remove-Item $prDir -Recurse -Force; $remote = "" }
        if (-not $remote) {
            gh repo clone $PrRepo $prDir -- --quiet 2> $null
            if ($LASTEXITCODE -ne 0) { Write-Host "Could not clone $PrRepo (does it exist, with a README on main?)"; exit 1 }
        }
    }
    $ErrorActionPreference = "Stop"
}

$db = Join-Path $root "demo.db"
if ($Fresh -and (Test-Path $db)) { Remove-Item $db; Write-Host "Removed demo.db (saved fixes forgotten)" }
$patches = Join-Path $root "patches"
if ($Fresh -and (Test-Path $patches)) { Remove-Item $patches -Recurse; Write-Host "Removed patches\ (generated fix files)" }
$live = Join-Path $root "upstream\live_response.json"
if ($Fresh -and (Test-Path $live)) { Remove-Item $live; Write-Host "Reset the Edit JSON response" }

$upCmd = "Set-Location '$root'; & '$py' -m uvicorn upstream.mock_maps:app --port 9000"
$pxCmd = "Set-Location '$root'; " +
         "`$env:HEALER_ADMIN_TOKEN='$Token'; `$env:HEALER_ALLOW_HTTP='1'; `$env:HEALER_ALLOW_PRIVATE='1'; " +
         "`$env:HEALER_DB='$db'; `$env:HEALER_ENGINE='$Engine'; `$env:HEALER_CORS_ORIGINS='$Origins'; " +
         "`$env:HEALER_RULES_FIRST='$(if ($ModelOnly) { '0' } else { '1' })'; " +
         "`$env:HEALER_LLM_MIN_INTERVAL='0'; " +
         "`$env:HEALER_APPROVAL_BELOW='$($ReviewBelow.ToString([Globalization.CultureInfo]::InvariantCulture))'; " +
         $(if ($PrRepo) { "`$env:HEALER_PR_REPO='$PrRepo'; `$env:HEALER_PR_WORKDIR='$prDir'; " } else { "" }) +
         "& '$py' -m uvicorn healer.proxy:app --port 8000"

$uiCmd = "Set-Location '$(Join-Path $root 'frontend')'; & '$py' -m http.server 5500"

if ($PrintOnly) { $upCmd; $pxCmd; if (-not $NoPage) { $uiCmd }; exit 0 }

$shell = "powershell"
if ($IsLinux -or $IsMacOS) { $shell = "pwsh" }
# The key comes from .env (read by the proxy) or this window's environment; never from a command line.
Start-Process $shell -ArgumentList "-NoExit", "-Command", $upCmd
Start-Process $shell -ArgumentList "-NoExit", "-Command", $pxCmd
if (-not $NoPage) { Start-Process $shell -ArgumentList "-NoExit", "-Command", $uiCmd }

Write-Host ""
Write-Host "Starting..."
$ready = $false
for ($i = 0; $i -lt 30 -and -not $ready; $i++) {          # wait up to ~15 s for the proxy
    Start-Sleep -Milliseconds 500
    $ready = (Test-Up "http://localhost:8000/health/live") -and (Test-Up "http://localhost:9000/admin/drift")
}
if (-not $ready) { Write-Host "The servers are slow to start: check the new windows for an error." }
if ($ready -and -not $NoPage) {
    Start-Sleep -Milliseconds 500
    Start-Process "http://localhost:5500"                 # opens your default browser
    Write-Host "  demo page http://localhost:5500   (opened in your browser)"
}
Write-Host "  provider  http://localhost:9000/admin/drift"
Write-Host "  proxy     http://localhost:8000/health/live"
Write-Host "  admin token for the demo UI: $Token   (engine: $Engine$(if ($Engine -ne 'heuristic') { if ($ModelOnly) { ', model only' } else { ', rules first' } })$(if ($ReviewBelow -gt 0) { ", human review below $ReviewBelow" })$(if ($PrRepo) { ", pull requests to $PrRepo" }))"
