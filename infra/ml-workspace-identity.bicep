targetScope = 'resourceGroup'

@description('Prefix shared by the ML workspace resources, for example fwv2-ab12cd34.')
@minLength(3)
@maxLength(16)
param mlPrefix string
param location string = resourceGroup().location

resource storage 'Microsoft.Storage/storageAccounts@2025-06-01' existing = {
  name: '${replace(mlPrefix, '-', '')}ml'
}

resource vault 'Microsoft.KeyVault/vaults@2025-05-01' existing = {
  name: '${mlPrefix}-mlkv'
}

resource insights 'Microsoft.Insights/components@2020-02-02' existing = {
  name: '${mlPrefix}-ml-insights'
}

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' = {
  name: '${mlPrefix}-ml-identity'
  location: location
  tags: {
    project: 'filewize-v2'
    workstream: 'public-data-foundation'
    dataClassification: 'public-aggregate-only'
  }
}

var contributor = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'b24988ac-6180-42a0-ab88-20f7382dd24c')

resource storageControl 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: storage
  name: guid(storage.id, identity.id, 'ml-storage-control')
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: contributor
  }
}

resource storageData 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: storage
  name: guid(storage.id, identity.id, 'ml-workspace-blobs')
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
  }
}

resource vaultControl 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: vault
  name: guid(vault.id, identity.id, 'ml-vault-control')
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: contributor
  }
}

resource vaultData 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: vault
  name: guid(vault.id, identity.id, 'ml-workspace-secrets')
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '00482a5a-887f-4fb3-b363-3b7fe8e74483')
  }
}

resource insightsControl 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: insights
  name: guid(insights.id, identity.id, 'ml-insights-control')
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: contributor
  }
}

output identityId string = identity.id
output principalId string = identity.properties.principalId
