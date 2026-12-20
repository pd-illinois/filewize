targetScope = 'resourceGroup'

@description('Optional private-network variant of the workflow Function App; triggers are disabled by default.')
@minLength(3)
@maxLength(16)
param namePrefix string
param location string = resourceGroup().location
@description('Globally unique Function App name, checked before deployment.')
param workflowAppName string
param hostStorageAccountName string
param protectedStorageAccountName string
param serviceBusNamespaceName string
param applicationInsightsName string
@description('Enable only after private connectivity, package deployment and all dependencies are verified.')
param enableWorkflow bool = false

resource network 'Microsoft.Network/virtualNetworks@2024-05-01' existing = {
  name: '${namePrefix}-vnet'
}
resource functionsSubnet 'Microsoft.Network/virtualNetworks/subnets@2024-05-01' existing = {
  parent: network
  name: 'functions'
}
resource endpointsSubnet 'Microsoft.Network/virtualNetworks/subnets@2024-05-01' existing = {
  parent: network
  name: 'private-endpoints'
}
resource workflowIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: '${namePrefix}-workflow-id'
}
resource hostStorage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: hostStorageAccountName
}
resource protectedStorage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: protectedStorageAccountName
}
resource scheduler 'Microsoft.DurableTask/schedulers@2026-02-01' existing = {
  name: '${namePrefix}-scheduler'
}
resource insights 'Microsoft.Insights/components@2020-02-02' existing = {
  name: applicationInsightsName
}

resource insightsRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: insights
  name: guid(insights.id, workflowIdentity.id, '3913510d-42f4-4e42-8a64-420c390055eb')
  properties: {
    principalId: workflowIdentity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId(
      'Microsoft.Authorization/roleDefinitions',
      '3913510d-42f4-4e42-8a64-420c390055eb'
    )
  }
}

resource plan 'Microsoft.Web/serverfarms@2024-04-01' = {
  name: '${namePrefix}-flex'
  location: location
  kind: 'functionapp'
  sku: { name: 'FC1', tier: 'FlexConsumption' }
  properties: { reserved: true }
}

var settings = {
  AZURE_CLIENT_ID: workflowIdentity.properties.clientId
  FILEWIZE_TENANT_ID: tenant().tenantId
  FILEWIZE_SERVICEBUS_NAMESPACE: '${serviceBusNamespaceName}.servicebus.windows.net'
  FILEWIZE_COMMAND_QUEUE: 'cloud-taxpayer-case-commands'
  FILEWIZE_RESULT_QUEUE: 'cloud-taxpayer-case-results'
  FILEWIZE_EXCHANGE_ACCOUNT_URL: protectedStorage.properties.primaryEndpoints.blob
  FILEWIZE_PROTECTED_CONTAINER_PREFIX: 'cloudtaxpayer-'
  FILEWIZE_TABLE_ACCOUNT_URL: protectedStorage.properties.primaryEndpoints.table
  FILEWIZE_TABLE_PREFIX: 'CloudTaxpayer'
  FILEWIZE_SIMULATION_ENABLED: 'false'
  FILEWIZE_VERIFICATION_MOCK_PROOFING_ENABLED: 'false'
  AzureWebJobsStorage__accountName: hostStorage.name
  AzureWebJobsStorage__credential: 'managedidentity'
  AzureWebJobsStorage__clientId: workflowIdentity.properties.clientId
  ServiceBusConnection__fullyQualifiedNamespace: '${serviceBusNamespaceName}.servicebus.windows.net'
  ServiceBusConnection__credential: 'managedidentity'
  ServiceBusConnection__clientId: workflowIdentity.properties.clientId
  DURABLE_TASK_SCHEDULER_CONNECTION_STRING: 'Endpoint=${scheduler.properties.endpoint};TaskHub=CloudTaxpayer;Authentication=ManagedIdentity;ClientID=${workflowIdentity.properties.clientId}'
  APPLICATIONINSIGHTS_CONNECTION_STRING: insights.properties.ConnectionString
  APPLICATIONINSIGHTS_AUTHENTICATION_STRING: 'ClientId=${workflowIdentity.properties.clientId};Authorization=AAD'
  'AzureWebJobs.command_received.Disabled': string(!enableWorkflow)
  'AzureWebJobs.workflow_recovery_monitor.Disabled': string(!enableWorkflow)
}

resource workflow 'Microsoft.Web/sites@2024-04-01' = {
  name: workflowAppName
  location: location
  kind: 'functionapp,linux'
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${workflowIdentity.id}': {} }
  }
  properties: {
    serverFarmId: plan.id
    virtualNetworkSubnetId: functionsSubnet.id
    httpsOnly: true
    publicNetworkAccess: 'Disabled'
    functionAppConfig: {
      runtime: { name: 'python', version: '3.13' }
      deployment: {
        storage: {
          type: 'blobContainer'
          value: '${hostStorage.properties.primaryEndpoints.blob}deployment-packages'
          authentication: {
            type: 'UserAssignedIdentity'
            userAssignedIdentityResourceId: workflowIdentity.id
          }
        }
      }
      scaleAndConcurrency: { instanceMemoryMB: 2048, maximumInstanceCount: 40 }
    }
    siteConfig: {
      minTlsVersion: '1.2'
      scmMinTlsVersion: '1.2'
      ftpsState: 'Disabled'
      appSettings: map(items(settings), pair => { name: pair.key, value: string(pair.value) })
    }
  }
}

resource scmBasicAuth 'Microsoft.Web/sites/basicPublishingCredentialsPolicies@2024-04-01' = {
  parent: workflow
  name: 'scm'
  properties: { allow: false }
}
resource ftpBasicAuth 'Microsoft.Web/sites/basicPublishingCredentialsPolicies@2024-04-01' = {
  parent: workflow
  name: 'ftp'
  properties: { allow: false }
}

resource workflowDns 'Microsoft.Network/privateDnsZones@2024-06-01' = {
  name: 'privatelink.azurewebsites.net'
  location: 'global'
}
resource workflowDnsLink 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = {
  parent: workflowDns
  name: '${namePrefix}-workflow'
  location: 'global'
  properties: {
    virtualNetwork: { id: network.id }
    registrationEnabled: false
  }
}
resource workflowEndpoint 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: '${namePrefix}-workflow-app-pe'
  location: location
  properties: {
    subnet: { id: endpointsSubnet.id }
    privateLinkServiceConnections: [
      {
        name: 'workflow-app'
        properties: {
          privateLinkServiceId: workflow.id
          groupIds: ['sites']
        }
      }
    ]
  }
}
resource workflowDnsGroup 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: workflowEndpoint
  name: 'default'
  properties: {
    privateDnsZoneConfigs: [
      {
        name: 'sites'
        properties: { privateDnsZoneId: workflowDns.id }
      }
    ]
  }
  dependsOn: [workflowDnsLink]
}

output workflowName string = workflow.name
output privateEndpointId string = workflowEndpoint.id
