<#
.SYNOPSIS
  Packages the Azure Functions workflow for Linux (no Docker needed) and zip-deploys it to the
  Flex Consumption function app created by `azd provision`.
#>
. (Join-Path $PSScriptRoot 'common.ps1')

$root = Get-RepoRoot
$cfg = Get-AzdEnv
$python = if ($env:FILEWIZE_PYTHON) { $env:FILEWIZE_PYTHON } else { 'python' }
$work = Join-Path $root '.local\workflow-build'
Remove-Item $work -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force $work | Out-Null
$deps = Join-Path $work 'dependencies'
$wheels = Join-Path $work 'wheels'

& $python -m pip install --no-cache-dir --no-compile --only-binary=:all: --platform manylinux2014_x86_64 --python-version 3.13 --target $deps -r (Join-Path $root 'services\taxpayer\requirements.lock')
if ($LASTEXITCODE) { throw 'Dependency download failed' }
& $python -m pip wheel --no-cache-dir --no-deps --wheel-dir $wheels (Join-Path $root 'agents')
if ($LASTEXITCODE) { throw 'Agent wheel build failed' }
$wheel = (Get-ChildItem $wheels -Filter 'filewize_hosted_agents-*.whl' | Select-Object -First 1).FullName
& $python -m pip install --no-cache-dir --no-compile --no-deps --only-binary=:all: --target $deps $wheel
if ($LASTEXITCODE) { throw 'Agent wheel install failed' }
& $python (Join-Path $root 'tools\package-workflow.py') --cloud --agent-wheel $wheel --prebuilt-dependencies $deps
if ($LASTEXITCODE) { throw 'Packaging failed' }

$zip = Join-Path $root '.local\workflow-cloud-agent-bindings.zip'
Invoke-Az functionapp deploy --resource-group $cfg['AZURE_RESOURCE_GROUP'] --name $cfg['FILEWIZE_WORKFLOW_APP'] --src-path $zip --type zip | Out-Null
Write-Host 'Workflow package deployed.'
