# Create an ADDITIONAL admin on the production Neon database (others may already exist).
#
# Run from the repository root, with the VPN off:
#   powershell -ExecutionPolicy Bypass -File scripts\create_admin.ps1 -Username batota -FullName "Batota"
#
# The connection string and the password are typed at hidden prompts; neither is stored in a file, the
# command line or Git. Password policy: at least 10 characters and it must not contain the username or a
# part of the full name (4+ letters). The action is written to the audit trail.
# Alternative without this script: an admin signs in and adds the user under "Users & permissions".

param(
    [Parameter(Mandatory = $true)][string]$Username,
    [Parameter(Mandatory = $true)][string]$FullName
)

. (Join-Path $PSScriptRoot "neon_common.ps1")

Assert-Python
$url = Read-NeonUrl
Use-ProductionDatabase $url
Test-DatabaseConnection

try {
    Write-Step "Creating admin '$($Username.ToLower())' ($FullName)"
    Write-Host "Password: at least 10 characters, must not contain the username or the name; typed twice (hidden)." -ForegroundColor Yellow
    & $Python -m scripts.bootstrap_admin --add-admin --username $Username --full-name $FullName
    if ($LASTEXITCODE -ne 0) { Fail "Admin not created (see the message above)." }

    Write-Step "Verifying the audit chain"
    & $Python -m scripts.verify_audit
    if ($LASTEXITCODE -ne 0) { Fail "Audit chain verification failed." }
    Write-Host ""
    Write-Host "DONE. Sign in to the app as '$($Username.ToLower())'." -ForegroundColor Green
}
finally {
    Clear-DatabaseEnv
}
