targetScope = 'resourceGroup'

@minLength(3)
@maxLength(16)
param namePrefix string
param location string = resourceGroup().location
@description('Principal ID of the previously provisioned bootstrap managed identity.')
param bootstrapPrincipalId string
@description('Verified IPv4 outbound addresses for the portal, workers, and maintenance jobs.')
param outboundIpAddresses array = []
@description('User-approved: lets Azure-hosted services reach the public endpoint. Entra-only auth and TLS still apply; no taxpayer data is real.')
param allowAzureServices bool = false

resource azureServicesRule 'Microsoft.DBforPostgreSQL/flexibleServers/firewallRules@2024-08-01' = if (allowAzureServices) {
  parent: databaseServer
  name: 'AllowAllAzureServicesAndResourcesWithinAzureIps'
  properties: {
    startIpAddress: '0.0.0.0'
    endIpAddress: '0.0.0.0'
  }
}

resource bootstrapIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: '${namePrefix}-db-admin-id'
}

resource databaseServer 'Microsoft.DBforPostgreSQL/flexibleServers@2024-08-01' = {
  name: '${namePrefix}-pg'
  location: location
  sku: {
    name: 'Standard_B1ms'
    tier: 'Burstable'
  }
  properties: {
    version: '17'
    storage: { storageSizeGB: 32 }
    backup: { backupRetentionDays: 7 }
    authConfig: {
      activeDirectoryAuth: 'Enabled'
      passwordAuth: 'Disabled'
      tenantId: tenant().tenantId
    }
    network: { publicNetworkAccess: 'Enabled' }
  }
}

resource databaseAdmin 'Microsoft.DBforPostgreSQL/flexibleServers/administrators@2024-08-01' = {
  parent: databaseServer
  name: bootstrapPrincipalId
  properties: {
    principalName: bootstrapIdentity.name
    principalType: 'ServicePrincipal'
    tenantId: tenant().tenantId
  }
}

resource database 'Microsoft.DBforPostgreSQL/flexibleServers/databases@2024-08-01' = {
  parent: databaseServer
  name: 'filewize'
}

resource outboundRules 'Microsoft.DBforPostgreSQL/flexibleServers/firewallRules@2024-08-01' = [
  for address in outboundIpAddresses: {
    parent: databaseServer
    name: 'egress-${uniqueString(address)}'
    properties: {
      startIpAddress: address != '0.0.0.0' && address != '255.255.255.255' ? address : fail('Broad or unspecified firewall addresses are not allowed.')
      endIpAddress: address
    }
  }
]

output postgresHost string = databaseServer.properties.fullyQualifiedDomainName
output databaseName string = database.name
