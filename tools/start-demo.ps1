#Requires -Version 7.0
param(
    [switch]$NoExchange,
    [switch]$ExchangeOnly,
    [switch]$AuthorityOnly,
    [string]$FraudScoringEndpointUrl
)
$ErrorActionPreference = 'Stop'
if (([int]$NoExchange.IsPresent + [int]$ExchangeOnly.IsPresent + [int]$AuthorityOnly.IsPresent) -gt 1) {
    throw 'Choose only one of -NoExchange, -ExchangeOnly or -AuthorityOnly.'
}
if ($FraudScoringEndpointUrl -and ($NoExchange -or $ExchangeOnly)) {
    throw 'Fraud scoring requires the full demo or -AuthorityOnly mode.'
}
Set-Location (Split-Path $PSScriptRoot -Parent)
if (-not $IsWindows) { throw 'This prepared demo uses Windows DPAPI; run it in PowerShell 7 on this workstation.' }
$context = az account show --only-show-errors -o json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw 'Azure CLI sign-in is unavailable. Sign in interactively; do not share credentials.' }
if (-not $env:AZURE_SUBSCRIPTION_ID -or -not $env:AZURE_TENANT_ID) {
    throw 'Set AZURE_SUBSCRIPTION_ID and AZURE_TENANT_ID (azd env get-values) to the intended deployment.'
}
if ($context.id -ne $env:AZURE_SUBSCRIPTION_ID -or $context.tenantId -ne $env:AZURE_TENANT_ID) {
    throw 'Wrong Azure subscription/tenant; no demo process started.'
}
$operator = az ad signed-in-user show --query id -o tsv --only-show-errors
if ($LASTEXITCODE -ne 0 -or ($env:FILEWIZE_OPERATOR_OBJECT_ID -and $operator -ne $env:FILEWIZE_OPERATOR_OBJECT_ID)) {
    throw 'The signed-in operator does not match FILEWIZE_OPERATOR_OBJECT_ID; no identity is substituted.'
}
foreach ($file in @('.azure\local-identity.env', '.azure\portal.env')) {
    foreach ($line in Get-Content -LiteralPath $file) {
        if ($line -match '^([A-Z][A-Z0-9_]*)=(.*)$') {
            [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2], 'Process')
        }
    }
}
$directory = Join-Path (Get-Location) '.local'
$null = New-Item -ItemType Directory -Path $directory -Force
foreach ($role in @('ADMIN', 'APP')) {
    $path = Join-Path $directory "demo-$role.credential.xml"
    if (-not (Test-Path -LiteralPath $path)) {
        $bytes = [Security.Cryptography.RandomNumberGenerator]::GetBytes(32)
        $password = [Convert]::ToHexString($bytes).ToLowerInvariant()
        $secure = ConvertTo-SecureString $password -AsPlainText -Force
        [pscredential]::new("filewize_demo_$role", $secure) | Export-Clixml -LiteralPath $path
    }
    $credential = Import-Clixml -LiteralPath $path
    [Environment]::SetEnvironmentVariable(
        "FILEWIZE_DEMO_$($role)_PASSWORD", $credential.GetNetworkCredential().Password, 'Process'
    )
}
$env:AZURE_TOKEN_CREDENTIALS = 'AzureCliCredential'
$previousFraudScoringEndpointUrl = [Environment]::GetEnvironmentVariable(
    'FILEWIZE_FRAUD_SCORING_ENDPOINT_URL', 'Process'
)
$previousSimulationEnabled = [Environment]::GetEnvironmentVariable(
    'FILEWIZE_SIMULATION_ENABLED', 'Process'
)
try {
    if ($FraudScoringEndpointUrl) {
        $env:FILEWIZE_FRAUD_SCORING_ENDPOINT_URL = $FraudScoringEndpointUrl
        $env:FILEWIZE_SIMULATION_ENABLED = 'true'
    }
    if ($ExchangeOnly -or $AuthorityOnly) {
        $env:FILEWIZE_DATABASE_URL = "postgresql://filewize_demo_app:$($env:FILEWIZE_DEMO_APP_PASSWORD)@127.0.0.1:55432/filewize_demo"
        $settings = Get-Content -LiteralPath .azure\examiner.parameters.json -Raw | ConvertFrom-Json
        foreach ($property in $settings.parameters.exchangeSettings.value.PSObject.Properties) {
            [Environment]::SetEnvironmentVariable($property.Name, [string]$property.Value, 'Process')
        }
        if ($FraudScoringEndpointUrl) {
            $env:FILEWIZE_FRAUD_SCORING_ENDPOINT_URL = $FraudScoringEndpointUrl
            $env:FILEWIZE_SIMULATION_ENABLED = 'true'
        }
        [Environment]::SetEnvironmentVariable('FILEWIZE_DEMO_ADMIN_PASSWORD', $null, 'Process')
        [Environment]::SetEnvironmentVariable('FILEWIZE_DEMO_APP_PASSWORD', $null, 'Process')
        if ($AuthorityOnly) {
            $workload = ($env:FILEWIZE_AGENT_WORKLOADS | ConvertFrom-Json).FraudScoring
            if (-not ($workload -and $env:FILEWIZE_AGENT_OPERATIONS_OWNER -and
                $env:FILEWIZE_FRAUD_AUTHORITY_REQUEST_QUEUE -and $env:FILEWIZE_FRAUD_AUTHORITY_REPLY_QUEUE)) {
                throw 'Hired Fraud authority mapping/queues unavailable; no default identity substituted.'
            }
            & .venv\Scripts\python.exe -m filewize.cli authority-exchange --watch --role FraudScoring `
                --workload-id $workload --operator-id $env:FILEWIZE_AGENT_OPERATIONS_OWNER `
                --authority-requests $env:FILEWIZE_FRAUD_AUTHORITY_REQUEST_QUEUE `
                --authority-replies $env:FILEWIZE_FRAUD_AUTHORITY_REPLY_QUEUE
        } else {
            & .venv\Scripts\python.exe -m filewize.cli exchange --watch
        }
    } elseif ($NoExchange) {
        node tools\demo-local.mjs --no-exchange
    } else {
        node tools\demo-local.mjs
    }
    if ($LASTEXITCODE -ne 0) { throw 'The local demo failed; inspect the explicit error above.' }
} finally {
    [Environment]::SetEnvironmentVariable('FILEWIZE_DEMO_ADMIN_PASSWORD', $null, 'Process')
    [Environment]::SetEnvironmentVariable('FILEWIZE_DEMO_APP_PASSWORD', $null, 'Process')
    [Environment]::SetEnvironmentVariable('FILEWIZE_DATABASE_URL', $null, 'Process')
    [Environment]::SetEnvironmentVariable(
        'FILEWIZE_FRAUD_SCORING_ENDPOINT_URL', $previousFraudScoringEndpointUrl, 'Process'
    )
    [Environment]::SetEnvironmentVariable(
        'FILEWIZE_SIMULATION_ENABLED', $previousSimulationEnabled, 'Process'
    )
}
