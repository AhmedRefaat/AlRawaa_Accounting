# Import the company workbook (Docs\*.xlsx) into the production Neon database.
#
#   1. checks the connection (turn the VPN off first)
#   2. DRY RUN: validates every row and stages it - nothing is posted yet
#   3. shows the summary and the report files (data\import\, private, git-ignored)
#   4. asks you to type APPLY, then posts the batch atomically (all or nothing)
#   5. prints the totals now in the database and verifies the audit chain
#
# Run AFTER scripts\setup_production_db.ps1, from the repository root:
#   powershell -ExecutionPolicy Bypass -File scripts\import_production_data.ps1
#
# Re-running is safe: rows already imported are recognised and reported as "duplicate", never posted twice.

param(
    [string]$AdminUsername = "ahmed",
    [string]$Workbook = ""
)

. (Join-Path $PSScriptRoot "neon_common.ps1")

Assert-Python
if (-not $Workbook) {
    $files = @(Get-ChildItem (Join-Path $RepoRoot "Docs") -Filter *.xlsx | Where-Object { -not $_.Name.StartsWith("~$") })
    if ($files.Count -ne 1) { Fail "Expected exactly one .xlsx in Docs\ (found $($files.Count)). Pass -Workbook <path>." }
    $Workbook = $files[0].FullName
}
if (-not (Test-Path -LiteralPath $Workbook)) { Fail "Workbook not found: $Workbook" }
Write-Host "Workbook: $Workbook"
Write-Host "Close the workbook in Excel before continuing (the file must not change between dry run and apply)." -ForegroundColor Yellow

$url = Read-NeonUrl
Use-ProductionDatabase $url
Test-DatabaseConnection

try {
    Write-Step "Dry run (validates and stages the rows; nothing is posted)"
    $out = & $Python -m scripts.import_workbook $Workbook --dry-run --actor $AdminUsername --report-dir data\import 2>&1
    $out | ForEach-Object { Write-Host $_ }
    if ($LASTEXITCODE -ne 0) { Fail "Dry run failed (see above). Did you run setup_production_db.ps1 and is '$AdminUsername' the admin?" }
    $m = [regex]::Match(($out -join "`n"), 'dry-run batch (\d+)')
    if (-not $m.Success) { Fail "Could not read the batch number from the dry-run output." }
    $batch = $m.Groups[1].Value

    Write-Host ""
    Write-Host "Review before applying:" -ForegroundColor Yellow
    Write-Host "  data\import\batch_${batch}_discrepancies.csv   rows rejected / warnings (fix in Excel or enter in the app later)"
    Write-Host "  data\import\batch_${batch}_reconciliation.csv  totals per client/service"
    $answer = Read-Host "Type APPLY to import batch $batch into PRODUCTION (anything else cancels)"
    if ($answer -cne "APPLY") { Write-Host "Cancelled. Nothing was posted." -ForegroundColor Yellow; exit 0 }

    Write-Step "Applying batch $batch"
    & $Python -m scripts.import_workbook $Workbook --apply $batch --approved-by $AdminUsername --allow-production --report-dir data\import
    if ($LASTEXITCODE -ne 0) { Fail "Apply failed - nothing was posted (the batch is atomic)." }

    Write-Step "What is now in the database"
    $code = @"
import os, psycopg2
c = psycopg2.connect(os.environ['MIGRATION_DATABASE_URL'], connect_timeout=15)
q = {
  'clients (excl. company)': "select count(*) from clients where kind='client'",
  'services': "select count(*) from services s join clients c on c.id=s.client_id where c.kind='client'",
  'agreements (draft - approve in the app)': "select count(*) from agreement_versions where status='draft'",
  'client payments': 'select count(*) from receipt_headers',
  'payments total EGP': 'select (coalesce(sum(total_pt),0)/100.0)::numeric(16,2) from receipt_headers',
  'expenses': 'select count(*) from expenses',
  'expenses total EGP': 'select (coalesce(sum(amount_pt),0)/100.0)::numeric(16,2) from expenses',
}
with c.cursor() as cur:
    for label, sql in q.items():
        cur.execute(sql); print(f'  {label:42} {cur.fetchone()[0]:,}')
c.close()
"@
    $code | & $Python -

    Write-Step "Verifying the audit chain"
    & $Python -m scripts.verify_audit
    if ($LASTEXITCODE -ne 0) { Fail "Audit chain verification failed." }

    Write-Host ""
    Write-Host "DONE. Keep data\import\ private (it contains client data). Next: deploy on Streamlit." -ForegroundColor Green
}
finally {
    Clear-DatabaseEnv
}
