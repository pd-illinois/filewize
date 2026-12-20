// Phase 4: CPU cluster for the IDNet document-tampering model. Scale-to-zero, one node.
// Mirrors the eda-cpu pattern in ml-profile-compute.bicep (system identity, no local auth,
// no SSH). The operator role assignments already exist and are intentionally not repeated.
targetScope = 'resourceGroup'

@description('Prefix shared by the ML workspace resources, for example fwv2-ab12cd34.')
@minLength(3)
@maxLength(16)
param mlPrefix string
param location string = resourceGroup().location

param computeName string = 'idnet-cpu'
param vmSize string = 'Standard_D16ds_v5'

resource workspace 'Microsoft.MachineLearningServices/workspaces@2025-12-01' existing = {
  name: '${mlPrefix}-ml'
}

resource storage 'Microsoft.Storage/storageAccounts@2025-06-01' existing = {
  name: '${replace(mlPrefix, '-', '')}ml'
}

resource blobs 'Microsoft.Storage/storageAccounts/blobServices@2025-06-01' existing = {
  parent: storage
  name: 'default'
}

resource raw 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-06-01' existing = {
  parent: blobs
  name: 'admitted-raw'
}

resource jobs 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-06-01' existing = {
  parent: blobs
  name: 'ml-jobs'
}

var blobContributor = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
var blobReader = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1')

resource compute 'Microsoft.MachineLearningServices/workspaces/computes@2025-12-01' = {
  parent: workspace
  name: computeName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    computeType: 'AmlCompute'
    computeLocation: location
    disableLocalAuth: true
    properties: {
      vmSize: vmSize
      vmPriority: 'Dedicated'
      osType: 'Linux'
      remoteLoginPortPublicAccess: 'Disabled'
      enableNodePublicIp: true
      scaleSettings: {
        minNodeCount: 0
        maxNodeCount: 1
        nodeIdleTimeBeforeScaleDown: 'PT120S'
      }
    }
  }
}

resource computeRaw 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: raw
  name: guid(raw.id, compute.id, 'ml-input-read')
  properties: {
    principalId: compute.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: blobReader
  }
}

resource computeJobs 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: jobs
  name: guid(jobs.id, compute.id, 'ml-output-write')
  properties: {
    principalId: compute.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: blobContributor
  }
}

output computeId string = compute.id
output computePrincipalId string = compute.identity.principalId
