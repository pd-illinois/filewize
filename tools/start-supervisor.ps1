#Requires -Version 7.0
param([switch]$Once)
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot -Parent)
$context = az account show --only-show-errors -o json | ConvertFrom-Json
if (-not $env:AZURE_SUBSCRIPTION_ID -or -not $env:AZURE_TENANT_ID) {
    throw 'Set AZURE_SUBSCRIPTION_ID and AZURE_TENANT_ID (azd env get-values) to the intended deployment.'
}
if ($LASTEXITCODE -ne 0 -or
    $context.id -ne $env:AZURE_SUBSCRIPTION_ID -or
    $context.tenantId -ne $env:AZURE_TENANT_ID) {
    throw 'The intended Azure subscription/tenant is required; no bridge started.'
}
$operator = az ad signed-in-user show --query id -o tsv --only-show-errors
if ($LASTEXITCODE -ne 0 -or ($env:FILEWIZE_OPERATOR_OBJECT_ID -and $operator -ne $env:FILEWIZE_OPERATOR_OBJECT_ID)) {
    throw 'The signed-in operator does not match FILEWIZE_OPERATOR_OBJECT_ID; no identity substituted.'
}
foreach ($file in @('.azure\local-identity.env', '.azure\portal.env', '.azure\supervisor-workspace.env')) {
    foreach ($line in Get-Content -LiteralPath $file) {
        if ($line -match '^([A-Z][A-Z0-9_]*)=(.*)$') {
            [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2], 'Process')
        }
    }
}
$settings = Get-Content -LiteralPath .azure\examiner.parameters.json -Raw | ConvertFrom-Json
foreach ($property in $settings.parameters.exchangeSettings.value.PSObject.Properties) {
    [Environment]::SetEnvironmentVariable($property.Name, [string]$property.Value, 'Process')
}
$env:FILEWIZE_SUPERVISOR_REASSIGNMENT_ENABLED = 'false'
if (-not $env:FILEWIZE_SUPERVISOR_PROJECT_ID) { throw 'Supervisor project scope is required.' }
$credential = Import-Clixml -LiteralPath .local\demo-APP.credential.xml
$env:FILEWIZE_DATABASE_URL = "postgresql://filewize_demo_app:$($credential.GetNetworkCredential().Password)@127.0.0.1:55432/filewize_demo"
$credential = $null
$env:AZURE_TOKEN_CREDENTIALS = 'AzureCliCredential'
try {
    $arguments = @('-m', 'filewize.cli', 'supervisor-sync')
    if (-not $Once) { $arguments += '--watch' }
    & .venv\Scripts\python.exe @arguments
    if ($LASTEXITCODE -ne 0) { throw 'Supervisor bridge failed; inspect the explicit error above.' }
} finally {
    Remove-Item Env:\FILEWIZE_DATABASE_URL -ErrorAction SilentlyContinue
}
