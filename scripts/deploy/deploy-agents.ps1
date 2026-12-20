<#
.SYNOPSIS
  Deploys the hosted Foundry agents (agents/azure.yaml, preview) with the azd Foundry agents extension.
  Copies the relevant values from the root azd environment into a nested azd environment, checks
  that the values the agents need are present, then runs `azd deploy` inside agents/.

.NOTES
  Hosted agents are a preview feature: you need azd >= 1.32.0 and the azure.ai.agents extension
  (`azd extension install azure.ai.agents`). After the first deployment, record each agent's
  workload identity in FILEWIZE_AGENT_WORKLOADS_JSON and run `azd provision` again (see README).
#>
. (Join-Path $PSScriptRoot 'common.ps1')

$root = Get-RepoRoot
$cfg = Get-AzdEnv
$envName = "$($cfg['AZURE_ENV_NAME'])-agents"
$required = @(
    'AZURE_AI_PROJECT_ENDPOINT', 'AZURE_AI_MODEL_DEPLOYMENT_NAME', 'FILEWIZE_SERVICEBUS_NAMESPACE',
    'FILEWIZE_EXAMINER_URL', 'FILEWIZE_BINDING_FACTORY', 'FILEWIZE_NOTIFICATION_SENDER',
    'FILEWIZE_NOTIFICATION_HUMAN_SENDERS', 'FILEWIZE_FRAUD_TOOLBOX_ENDPOINT', 'FILEWIZE_AGENT_USER_ID',
    'FILEWIZE_AGENT_INSTANCE_ID', 'FILEWIZE_EXAMINER_ID', 'FILEWIZE_DISPATCH_NOTIFY_STATIC_REFERENCE',
    'FILEWIZE_TENANT_ID', 'TOOLBOX_ENDPOINT'
)
$values = @{}
foreach ($key in $cfg.Keys) { if ($key -like 'FILEWIZE_*' -or $key -like 'AZURE_*' -or $key -eq 'TOOLBOX_ENDPOINT') { $values[$key] = $cfg[$key] } }
if (-not $values.ContainsKey('FILEWIZE_TENANT_ID') -and $values.ContainsKey('AZURE_TENANT_ID')) { $values['FILEWIZE_TENANT_ID'] = $values['AZURE_TENANT_ID'] }
$missing = $required | Where-Object { -not $values.ContainsKey($_) -or -not $values[$_] }
if ($missing) {
    throw "Set these with 'azd env set NAME VALUE' in the root environment first (see README, 'Deploy the hosted agents'): $($missing -join ', ')"
}

Push-Location (Join-Path $root 'agents')
try {
    azd env new $envName --no-prompt 2>$null | Out-Null
    azd env select $envName
    foreach ($key in $values.Keys) { azd env set $key $values[$key] | Out-Null }
    azd deploy --no-prompt
    if ($LASTEXITCODE) { throw 'azd deploy for the hosted agents failed' }
}
finally { Pop-Location }
