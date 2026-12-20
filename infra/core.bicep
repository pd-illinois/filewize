targetScope = 'resourceGroup'

@description('Resource name prefix shared by every taxpayer-* module, for example fwv2-ab12cd34. 16 characters or fewer.')
@minLength(3)
@maxLength(16)
param namePrefix string
param location string = resourceGroup().location
@description('Existing protected storage account created by storage-parents.bicep.')
param protectedStorageAccountName string
@description('Container registry name: 5-50 lowercase alphanumeric characters, globally unique.')
@minLength(5)
@maxLength(50)
param registryName string
@description('Object id of the administrator or local development identity that may send and receive on the case queues.')
param localPrincipalId string
@allowed(['User', 'ServicePrincipal'])
param localPrincipalType string = 'User'
param tenantId string = tenant().tenantId
param simulationEnabled bool = false

var settings = {
  FILEWIZE_TENANT_ID: tenantId
  FILEWIZE_SERVICEBUS_NAMESPACE: '${bus.name}.servicebus.windows.net'
  FILEWIZE_COMMAND_QUEUE: commands.name
  FILEWIZE_RESULT_QUEUE: results.name
  FILEWIZE_EXAMINER_QUEUE: decisions.name
  FILEWIZE_EXCHANGE_ACCOUNT_URL: protectedStorage.properties.primaryEndpoints.blob
  FILEWIZE_BLOB_ACCOUNT_URL: protectedStorage.properties.primaryEndpoints.blob
  FILEWIZE_QUARANTINE_CONTAINER: 'quarantine'
  FILEWIZE_TABLE_ACCOUNT_URL: protectedStorage.properties.primaryEndpoints.table
  FILEWIZE_SIMULATION_ENABLED: string(simulationEnabled)
  FILEWIZE_SIMULATION_POLICY_VERSION: 'synthetic-v1'
}

resource workflowIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-workflow-id'
  location: location
}
resource examinerIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-examiner-id'
  location: location
}
resource protectedStorage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: protectedStorageAccountName
}
resource protectedBlobs 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' existing = {
  parent: protectedStorage
  name: 'default'
}
var containerNames = ['snapshots', 'assessments', 'policies', 'receipts', 'authorizations', 'commands', 'quarantine', 'id-extractions']
resource containers 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = [
  for name in containerNames: {
    parent: protectedBlobs
    name: name
    properties: { publicAccess: 'None' }
  }
]
resource tableService 'Microsoft.Storage/storageAccounts/tableServices@2023-05-01' existing = {
  parent: protectedStorage
  name: 'default'
}
resource caseQueue 'Microsoft.Storage/storageAccounts/tableServices/tables@2023-05-01' = {
  parent: tableService
  name: 'CaseQueue'
}
resource examinerOutbox 'Microsoft.Storage/storageAccounts/tableServices/tables@2023-05-01' = {
  parent: tableService
  name: 'ExaminerOutbox'
}
resource bus 'Microsoft.ServiceBus/namespaces@2024-01-01' = {
  name: '${namePrefix}-bus'
  location: location
  sku: { name: 'Standard', tier: 'Standard' }
  properties: {
    minimumTlsVersion: '1.2'
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
  }
}
var queueSettings = {
  lockDuration: 'PT1M'
  maxDeliveryCount: 10
  defaultMessageTimeToLive: 'P7D'
  deadLetteringOnMessageExpiration: true
  requiresDuplicateDetection: true
  duplicateDetectionHistoryTimeWindow: 'PT10M'
  enablePartitioning: false
  maxSizeInMegabytes: 1024
}
resource commands 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' = {
  parent: bus
  name: 'case-commands'
  properties: queueSettings
}
resource results 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' = {
  parent: bus
  name: 'case-results'
  properties: queueSettings
}
resource decisions 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' = {
  parent: bus
  name: 'examiner-decisions'
  properties: queueSettings
}
resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: '${namePrefix}-logs'
  location: location
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
    workspaceCapping: { dailyQuotaGb: 1 }
  }
}
resource insights 'Microsoft.Insights/components@2020-02-02' = {
  name: '${namePrefix}-insights'
  location: location
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: logs.id
    DisableLocalAuth: true
  }
}
resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' = {
  name: registryName
  location: location
  sku: { name: 'Basic' }
  properties: { adminUserEnabled: false, publicNetworkAccess: 'Enabled' }
}
resource environment 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: '${namePrefix}-apps'
  location: location
  properties: {
    workloadProfiles: [{ name: 'Consumption', workloadProfileType: 'Consumption' }]
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logs.properties.customerId
        sharedKey: logs.listKeys().primarySharedKey
      }
    }
  }
}

var roles = {
  sender: '69a216fc-b8fb-44d8-bc22-1f3c2cd27a39'
  receiver: '4f6d3b9b-027b-4f4c-9142-0e5a2a2247e0'
  blobReader: '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1'
  blobWriter: 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
  tableReader: '76199698-9eea-4c19-bc75-cec21354c6b6'
  tableWriter: '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3'
}
var principals = [
  { id: workflowIdentity.properties.principalId, type: 'ServicePrincipal' }
  { id: examinerIdentity.properties.principalId, type: 'ServicePrincipal' }
  { id: localPrincipalId, type: localPrincipalType }
]
var principalKeys = [workflowIdentity.id, examinerIdentity.id, localPrincipalId]
// Workflow and agent identities cannot send workforce decisions.
var commandGrants = [{ principal: 0, role: roles.receiver }, { principal: 2, role: roles.sender }]
var resultGrants = [{ principal: 0, role: roles.sender }, { principal: 2, role: roles.receiver }]
var decisionGrants = [{ principal: 1, role: roles.sender }, { principal: 2, role: roles.receiver }]
resource commandRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for grant in commandGrants: {
    scope: commands
    name: guid(commands.id, principalKeys[grant.principal], grant.role)
    properties: {
      principalId: principals[grant.principal].id
      principalType: principals[grant.principal].type
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', grant.role)
    }
  }
]
resource resultRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for grant in resultGrants: {
    scope: results
    name: guid(results.id, principalKeys[grant.principal], grant.role)
    properties: {
      principalId: principals[grant.principal].id
      principalType: principals[grant.principal].type
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', grant.role)
    }
  }
]
resource decisionRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for grant in decisionGrants: {
    scope: decisions
    name: guid(decisions.id, principalKeys[grant.principal], grant.role)
    properties: {
      principalId: principals[grant.principal].id
      principalType: principals[grant.principal].type
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', grant.role)
    }
  }
]
var blobGrants = [
  { container: 0, principal: 0, role: roles.blobReader }
  { container: 0, principal: 2, role: roles.blobWriter }
  { container: 1, principal: 0, role: roles.blobWriter }
  { container: 1, principal: 2, role: roles.blobReader }
  { container: 2, principal: 0, role: roles.blobWriter }
  { container: 2, principal: 2, role: roles.blobReader }
  { container: 3, principal: 0, role: roles.blobWriter }
  { container: 3, principal: 2, role: roles.blobReader }
  { container: 4, principal: 0, role: roles.blobReader }
  { container: 4, principal: 2, role: roles.blobWriter }
  { container: 5, principal: 0, role: roles.blobWriter }
  { container: 6, principal: 2, role: roles.blobWriter }
]
resource blobRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for grant in blobGrants: {
    scope: containers[grant.container]
    name: guid(containers[grant.container].id, principalKeys[grant.principal], grant.role)
    properties: {
      principalId: principals[grant.principal].id
      principalType: principals[grant.principal].type
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', grant.role)
    }
  }
]
var projectionGrants = [{ principal: 0, role: roles.tableWriter }, { principal: 1, role: roles.tableReader }]
resource projectionRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for grant in projectionGrants: {
    scope: caseQueue
    name: guid(caseQueue.id, principalKeys[grant.principal], grant.role)
    properties: {
      principalId: principals[grant.principal].id
      principalType: 'ServicePrincipal'
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', grant.role)
    }
  }
]
resource outboxRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: examinerOutbox
  name: guid(examinerOutbox.id, examinerIdentity.id, roles.tableWriter)
  properties: {
    principalId: examinerIdentity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.tableWriter)
  }
}
resource pullRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: registry
  name: guid(registry.id, examinerIdentity.id, 'acr-pull')
  properties: {
    principalId: examinerIdentity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId(
      'Microsoft.Authorization/roleDefinitions',
      '7f951dda-4ed3-4680-a7ca-43fe172d538d'
    )
  }
}

output registryServer string = registry.properties.loginServer
output registryName string = registry.name
output serviceBusName string = bus.name
output environmentName string = environment.name
output environmentDomain string = environment.properties.defaultDomain
output applicationInsightsName string = insights.name
output examinerIdentityName string = examinerIdentity.name
output workflowIdentityName string = workflowIdentity.name
output exchangeSettings object = settings
