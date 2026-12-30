# Shared helpers for the production setup/import scripts (dot-sourced, not run directly).
#
# The Neon connection string is asked for at run time with hidden input and only lives in this
# PowerShell process (environment variables of the process). It is never written to a file, a log,
# the command line or Git.

# Native commands (python) are checked with $LASTEXITCODE; "Stop" would turn Python's stderr log lines into
# fatal errors on Windows PowerShell 5.1.
$ErrorActionPreference = "Continue"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $RepoRoot ".venv\Scripts\python.exe"

function Write-Step([string]$text) { Write-Host ""; Write-Host "==> $text" -ForegroundColor Cyan }
function Fail([string]$text) { Write-Host ""; Write-Host "ERROR: $text" -ForegroundColor Red; exit 1 }

function Assert-Python {
    if (-not (Test-Path $Python)) {
        Fail "Python venv not found at $Python. Create it first: python -m venv .venv; .\.venv\Scripts\pip install -r requirements.txt"
    }
}

function Read-NeonUrl {
    <#
    Ask for the Neon connection string (hidden), accept the pooled or the direct one and return the
    DIRECT one (host without "-pooler"): migrations and the import need a direct session.
    #>
    Write-Host "Paste the Neon connection string (Neon console > Connect). Input is hidden." -ForegroundColor Yellow
    $secure = Read-Host -AsSecureString "Connection string"
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { $url = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }

    # Tolerate copy/paste extras: surrounding spaces/quotes or the "psql '...'" snippet form.
    $url = $url.Trim().Trim("'", '"')
    if ($url.StartsWith("psql ")) { $url = $url.Substring(5).Trim().Trim("'", '"') }
    if ($url -notmatch '^postgres(ql)?://[^:]+:[^@]+@[^/]+/\w+') { Fail "That does not look like a Neon connection string (postgresql://user:password@host/db?sslmode=require)." }
    if ($url -match ':x{6,}@') { Fail "The password is masked (xxxx). In Neon's Connect dialog click 'Show password', then copy again." }
    if ($url -notmatch 'sslmode=') { $url += ($(if ($url.Contains('?')) { '&' } else { '?' }) + 'sslmode=require') }

    $direct = $url -replace '-pooler\.', '.'
    $hostName = ($direct -split '@', 2)[1].Split('/')[0]
    Write-Host "Using the DIRECT endpoint: $hostName"
    return $direct
}

function Use-ProductionDatabase([string]$directUrl) {
    # MIGRATION_DATABASE_URL is read by Alembic and by every private CLI tool (scripts/*).
    $env:MIGRATION_DATABASE_URL = $directUrl
    $env:DATABASE_URL = $directUrl
    $env:APP_ENV = "production"
    $env:LOG_LEVEL = "WARNING"
    $env:PYTHONIOENCODING = "utf-8"
    Set-Location $RepoRoot
}

function Test-DatabaseConnection {
    Write-Step "Checking the connection to Neon (switch the VPN OFF if this fails)"
    $code = @"
import os, sys, psycopg2
try:
    c = psycopg2.connect(os.environ['MIGRATION_DATABASE_URL'], connect_timeout=15)
    with c.cursor() as cur:
        cur.execute('select version()'); print('connected:', cur.fetchone()[0].split(' on ')[0])
    c.close()
except Exception as e:
    print('connection failed:', type(e).__name__, str(e).splitlines()[0] if str(e) else '', file=sys.stderr); sys.exit(1)
"@
    # Code goes through stdin: Windows PowerShell 5.1 mangles quotes in multi-line "-c" arguments.
    $code | & $Python -
    if ($LASTEXITCODE -ne 0) { Fail "Cannot reach Neon. Turn the VPN off, check the connection string and try again." }
}

function Clear-DatabaseEnv {
    Remove-Item Env:MIGRATION_DATABASE_URL, Env:DATABASE_URL -ErrorAction SilentlyContinue
}
