# One-time production database setup on Neon.
#
#   1. checks the connection (turn the VPN off first)
#   2. creates/updates all tables:  alembic upgrade head  (migrations 0001 .. latest)
#   3. creates the first admin (password typed twice, hidden; never stored in a file)
#   4. verifies the audit chain
#
# Run from the repository root:
#   powershell -ExecutionPolicy Bypass -File scripts\setup_production_db.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\setup_production_db.ps1 -AdminUsername ahmed -AdminFullName "Ahmed Mohamed"
#
# Safe to re-run: migrations are idempotent and the admin step refuses if an admin already exists.

param(
    [string]$AdminUsername = "ahmed",
    [string]$AdminFullName = "Ahmed Mohamed"
)

. (Join-Path $PSScriptRoot "neon_common.ps1")

Assert-Python
$url = Read-NeonUrl
Use-ProductionDatabase $url
Test-DatabaseConnection

try {
    Write-Step "Creating / updating the database schema (alembic upgrade head)"
    & $Python -m alembic upgrade head
    if ($LASTEXITCODE -ne 0) { Fail "Migration failed (see the message above)." }
    & $Python -m alembic current

    Write-Step "Creating the first admin '$AdminUsername'"
    Write-Host "Choose the admin password: at least 10 characters, must not contain the username or your name;" -ForegroundColor Yellow
    Write-Host "you will type it twice (nothing is shown while typing)." -ForegroundColor Yellow
    & $Python -m scripts.bootstrap_admin --username $AdminUsername --full-name $AdminFullName
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Admin not created (an admin may already exist - that is fine on a re-run)." -ForegroundColor Yellow
    }

    Write-Step "Verifying the audit chain"
    & $Python -m scripts.verify_audit
    if ($LASTEXITCODE -ne 0) { Fail "Audit chain verification failed." }

    Write-Host ""
    Write-Host "DONE. Database is ready. Next: scripts\import_production_data.ps1 to load the Excel data." -ForegroundColor Green
}
finally {
    Clear-DatabaseEnv
}
