<#
.SYNOPSIS
  Creates (or updates) the four Entra app registrations from infra/entra/*.json and records their
  client ids in the azd environment. Safe to re-run. Runs as the azd `preprovision` hook.

.NOTES
  Needs permission to create app registrations in the tenant (Application Developer or higher).
  Granting admin consent for the SPA -> API scopes needs a Cloud Application Administrator;
  the script tries and prints a warning if it is not permitted. Assign the Taxpayer / Examiner
  app roles to your demo users in the portal (Enterprise applications > Users and groups).
#>
. (Join-Path $PSScriptRoot 'common.ps1')

$root = Get-RepoRoot
$graph = 'https://graph.microsoft.com/v1.0'

function Initialize-App([string]$ManifestName, [bool]$IsApi) {
    $manifest = Get-Content (Join-Path $root "infra\entra\$ManifestName.json") -Raw | ConvertFrom-Json
    $existing = Invoke-Az ad app list --display-name $manifest.displayName --query '[0]' -o json | ConvertFrom-Json
    if (-not $existing) {
        $existing = Invoke-Az ad app create --display-name $manifest.displayName --sign-in-audience AzureADMyOrg -o json | ConvertFrom-Json
        Write-Host "Created app registration $($manifest.displayName)"
    }
    $body = $manifest | ConvertTo-Json -Depth 20 | ConvertFrom-Json
    foreach ($property in 'displayName', 'passwordCredentials', 'keyCredentials') { $body.PSObject.Properties.Remove($property) }
    if ($IsApi) { $body | Add-Member -NotePropertyName identifierUris -NotePropertyValue @("api://$($existing.appId)") }
    Invoke-GraphPatch "$graph/applications/$($existing.id)" $body
    if (-not (Invoke-Az ad sp list --filter "appId eq '$($existing.appId)'" --query '[0].id' -o tsv)) {
        Invoke-Az ad sp create --id $existing.appId -o none | Out-Null
    }
    [pscustomobject]@{ AppId = $existing.appId; ObjectId = $existing.id; Manifest = $manifest }
}

function Grant-SpaAccess($Spa, $Api, [string]$ScopeId) {
    Invoke-GraphPatch "$graph/applications/$($Api.ObjectId)" @{
        api = @{ preAuthorizedApplications = @(@{ appId = $Spa.AppId; delegatedPermissionIds = @($ScopeId) }) }
    }
    Invoke-GraphPatch "$graph/applications/$($Spa.ObjectId)" @{
        requiredResourceAccess = @(@{ resourceAppId = $Api.AppId; resourceAccess = @(@{ id = $ScopeId; type = 'Scope' }) })
    }
}

$taxpayerApi = Initialize-App 'local-api' $true
$workforceApi = Initialize-App 'workforce-api' $true
$portalSpa = Initialize-App 'portal-spa' $false
$workforceSpa = Initialize-App 'workforce-spa' $false

Grant-SpaAccess $portalSpa $taxpayerApi $taxpayerApi.Manifest.api.oauth2PermissionScopes[0].id
Grant-SpaAccess $workforceSpa $workforceApi $workforceApi.Manifest.api.oauth2PermissionScopes[0].id

try {
    Invoke-Az ad app permission admin-consent --id $portalSpa.AppId 2>$null | Out-Null
    Invoke-Az ad app permission admin-consent --id $workforceSpa.AppId 2>$null | Out-Null
}
catch { Write-Warning 'Could not grant admin consent automatically; a tenant admin must grant it (see README, post-provision steps).' }

Set-AzdEnv FILEWIZE_TAXPAYER_API_CLIENT_ID $taxpayerApi.AppId
Set-AzdEnv FILEWIZE_WORKFORCE_API_CLIENT_ID $workforceApi.AppId
Set-AzdEnv FILEWIZE_PORTAL_SPA_CLIENT_ID $portalSpa.AppId
Set-AzdEnv FILEWIZE_WORKFORCE_SPA_CLIENT_ID $workforceSpa.AppId
Write-Host 'Entra app registrations are ready.'
