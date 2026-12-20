<#
.SYNOPSIS
  azd `predeploy` hook. Builds the three images in Azure Container Registry (no local Docker needed),
  records their immutable digests in the azd environment and re-runs `azd provision` so the
  container apps switch from the placeholder image to the real ones.

.NOTES
  The Bicep modules only accept digest-pinned images from the deployed registry, which is why
  this hook uses `az acr build` plus a re-provision instead of the default azd container app deploy.
#>
. (Join-Path $PSScriptRoot 'common.ps1')

$root = Get-RepoRoot
$cfg = Get-AzdEnv
foreach ($required in 'AZURE_CONTAINER_REGISTRY_NAME', 'AZURE_CONTAINER_REGISTRY_ENDPOINT', 'AZURE_TENANT_ID', 'FILEWIZE_PORTAL_SPA_CLIENT_ID', 'FILEWIZE_TAXPAYER_API_CLIENT_ID') {
    if (-not $cfg.ContainsKey($required)) { throw "Missing azd value $required. Run 'azd provision' first (the preprovision hook creates the Entra apps)." }
}
$registry = $cfg['AZURE_CONTAINER_REGISTRY_NAME']
$server = $cfg['AZURE_CONTAINER_REGISTRY_ENDPOINT']
$tag = (Get-Date -Format 'yyyyMMddHHmmss')

function Publish-Image([string]$Repository, [string]$Dockerfile, [string[]]$BuildArgs, [string]$EnvName) {
    Write-Host "Building $Repository in $registry ..."
    $acrArgs = @('acr', 'build', '--registry', $registry, '--image', "${Repository}:$tag", '--file', $Dockerfile)
    foreach ($buildArg in $BuildArgs) { $acrArgs += @('--build-arg', $buildArg) }
    Invoke-Az @acrArgs $root | Out-Null
    $digest = (Invoke-Az acr repository show --name $registry --image "${Repository}:$tag" --query digest -o tsv).Trim()
    if ($digest -notmatch '^sha256:[0-9a-f]{64}$') { throw "Unexpected digest '$digest' for $Repository" }
    Set-AzdEnv $EnvName "$server/${Repository}@$digest"
}

$apiScope = "api://$($cfg['FILEWIZE_TAXPAYER_API_CLIENT_ID'])/Cases.Access"
Publish-Image 'filewize/portal' 'services/taxpayer/Dockerfile' @(
    "VITE_TENANT_ID=$($cfg['AZURE_TENANT_ID'])",
    "VITE_PORTAL_CLIENT_ID=$($cfg['FILEWIZE_PORTAL_SPA_CLIENT_ID'])",
    "VITE_API_SCOPE=$apiScope") 'FILEWIZE_PORTAL_IMAGE'
Publish-Image 'filewize/backend' 'services/dispatcher/Dockerfile' @() 'FILEWIZE_BACKEND_IMAGE'
Publish-Image 'filewize/examiner' 'services/examiner/Dockerfile' @() 'FILEWIZE_EXAMINER_IMAGE'

Write-Host 'Re-running azd provision with the new image digests ...'
azd provision --no-prompt
if ($LASTEXITCODE) { throw 'azd provision failed' }
