<#
.SYNOPSIS
  Runs the one-off Container Apps jobs that create the database roles and grants (including the
  case_representatives(case_id, route) grant), in dependency order, and waits for each to finish.
  Safe to re-run; every job is idempotent. Requires the container apps CLI extension.
#>
. (Join-Path $PSScriptRoot 'common.ps1')

$cfg = Get-AzdEnv
if (-not $cfg.ContainsKey('FILEWIZE_BACKEND_IMAGE')) { throw 'Run the image build first (azd deploy).' }
$resourceGroup = $cfg['AZURE_RESOURCE_GROUP']
$prefix = $cfg['FILEWIZE_NAME_PREFIX']
$roles = @('bootstrap', 'release-grant', 'supervisor-init', 'examiner-journey', 'taxpayer-help', 'exam-asst', 'roster')

foreach ($role in $roles) {
    $job = "$prefix-$role"
    $exists = Invoke-Az containerapp job list --resource-group $resourceGroup --query "[?name=='$job'].name" -o tsv
    if (-not $exists) { Write-Host "Skipping $role (job not deployed yet)"; continue }
    Write-Host "Starting job $job ..."
    $execution = (Invoke-Az containerapp job start --name $job --resource-group $resourceGroup --query name -o tsv).Trim()
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep -Seconds 10
        $status = (Invoke-Az containerapp job execution show --name $job --resource-group $resourceGroup --job-execution-name $execution --query properties.status -o tsv).Trim()
        if ($status -in 'Succeeded', 'Failed', 'Stopped') { break }
    }
    Write-Host "  $job -> $status"
    if ($status -ne 'Succeeded') { throw "Job $job finished with status '$status'. Check its logs in Log Analytics." }
}
