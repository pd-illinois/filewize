targetScope = 'resourceGroup'

@minLength(3)
@maxLength(24)
param storageAccountName string
param location string = resourceGroup().location
@description('Set to Disabled only when clients reach storage through private endpoints. Shared-key access is always disabled.')
@allowed(['Enabled', 'Disabled'])
param publicNetworkAccess string = 'Enabled'

resource account 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: storageAccountName
  location: location
  kind: 'StorageV2'
  sku: { name: 'Standard_LRS' }
  properties: {
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    publicNetworkAccess: publicNetworkAccess
  }
}

output accountName string = account.name
output accountId string = account.id
