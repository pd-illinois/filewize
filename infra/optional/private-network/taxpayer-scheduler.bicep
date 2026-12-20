targetScope = 'resourceGroup'

@description('Optional private-network variant of the workflow scheduler.')
param namePrefix string
param location string = resourceGroup().location

resource workflowIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: '${namePrefix}-workflow-id'
}

resource scheduler 'Microsoft.DurableTask/schedulers@2026-02-01' = {
  name: '${namePrefix}-scheduler'
  location: location
  properties: {
    ipAllowlist: []
    publicNetworkAccess: 'Disabled'
    sku: { name: 'Consumption' }
  }
}
resource taskHub 'Microsoft.DurableTask/schedulers/taskHubs@2026-02-01' = {
  parent: scheduler
  name: 'CloudTaxpayer'
  properties: {}
}
resource schedulerRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: taskHub
  name: guid(taskHub.id, workflowIdentity.id, '0ad04412-c4d5-4796-b79c-f76d14c8d402')
  properties: {
    principalId: workflowIdentity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId(
      'Microsoft.Authorization/roleDefinitions',
      '0ad04412-c4d5-4796-b79c-f76d14c8d402'
    )
  }
}

output schedulerName string = scheduler.name
output schedulerEndpoint string = scheduler.properties.endpoint
output taskHubName string = taskHub.name
