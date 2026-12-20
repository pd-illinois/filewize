<#
.SYNOPSIS
  Adds the deployed portal and Workbench origins as SPA redirect URIs on their Entra apps.
#>
. (Join-Path $PSScriptRoot 'common.ps1')

$cfg = Get-AzdEnv
$graph = 'https://graph.microsoft.com/v1.0'

function Set-Redirect([string]$ClientId, [string[]]$Uris) {
    $app = Invoke-Az ad app show --id $ClientId --query '{id:id,uris:spa.redirectUris}' -o json | ConvertFrom-Json
    $merged = @($app.uris) + $Uris | Where-Object { $_ } | Select-Object -Unique
    Invoke-GraphPatch "$graph/applications/$($app.id)" @{ spa = @{ redirectUris = @($merged) } }
}

if ($cfg['FILEWIZE_PORTAL_ORIGIN']) {
    Set-Redirect $cfg['FILEWIZE_PORTAL_SPA_CLIENT_ID'] @($cfg['FILEWIZE_PORTAL_ORIGIN'], 'http://localhost:5173')
}
if ($cfg['FILEWIZE_EXAMINER_URL']) {
    Set-Redirect $cfg['FILEWIZE_WORKFORCE_SPA_CLIENT_ID'] @($cfg['FILEWIZE_EXAMINER_URL'])
}
Write-Host 'SPA redirect URIs updated.'
