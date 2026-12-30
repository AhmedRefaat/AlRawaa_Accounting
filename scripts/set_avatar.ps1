# Set a user's profile picture on the production Neon database.
#
# Run from the repository root, with the VPN off:
#   powershell -ExecutionPolicy Bypass -File scripts\set_avatar.ps1 -Username batota -Image assets\usersLogo\Designer-3.png
#
# The connection string is typed at a hidden prompt and is not stored anywhere. The change is audited.
# Alternative without this script: sign in to the app > My account > Profile picture (or, as admin,
# Users & permissions > choose the user > Profile).

param(
    [Parameter(Mandatory = $true)][string]$Username,
    [Parameter(Mandatory = $true)][string]$Image
)

. (Join-Path $PSScriptRoot "neon_common.ps1")

if (-not (Test-Path -LiteralPath $Image)) { Fail "Image not found: $Image" }
$Image = (Resolve-Path -LiteralPath $Image).Path

Assert-Python
$url = Read-NeonUrl
Use-ProductionDatabase $url
Test-DatabaseConnection

try {
    Write-Step "Setting the profile picture of '$($Username.ToLower())'"
    & $Python -m scripts.set_avatar --username $Username --image $Image
    if ($LASTEXITCODE -ne 0) { Fail "Picture not set (see the message above)." }
    Write-Host ""
    Write-Host "DONE. The picture appears after the user's next page load." -ForegroundColor Green
}
finally {
    Clear-DatabaseEnv
}
