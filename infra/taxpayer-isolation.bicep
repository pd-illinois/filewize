targetScope = 'resourceGroup'

@description('Per-component managed identities, Service Bus queues and narrow role assignments.')
@minLength(3)
@maxLength(38)
param namePrefix string
param location string = resourceGroup().location
param storageAccountName string
param serviceBusNamespaceName string
param registryName string
param documentAccountName string
param examinerIdentityName string

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: storageAccountName
}
resource blobs 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' existing = {
  parent: storage
  name: 'default'
}
resource tables 'Microsoft.Storage/storageAccounts/tableServices@2023-05-01' existing = {
  parent: storage
  name: 'default'
}
resource bus 'Microsoft.ServiceBus/namespaces@2024-01-01' existing = {
  name: serviceBusNamespaceName
}
resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = {
  name: registryName
}
resource documents 'Microsoft.CognitiveServices/accounts@2023-05-01' existing = {
  name: documentAccountName
}
resource examiner 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: examinerIdentityName
}

resource portal 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-portal-id'
  location: location
}
resource exchange 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-exchange-id'
  location: location
}
resource publisher 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-publisher-id'
  location: location
}
resource roster 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-roster-id'
  location: location
}
resource supervisor 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-supervisor-id'
  location: location
}
resource workflow 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-workflow-id'
  location: location
}
resource directory 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-directory-id'
  location: location
}
resource bootstrap 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-db-admin-id'
  location: location
}

var principalIds = [
  portal.properties.principalId
  exchange.properties.principalId
  publisher.properties.principalId
  roster.properties.principalId
  supervisor.properties.principalId
  workflow.properties.principalId
  examiner.properties.principalId
  bootstrap.properties.principalId
]
var principalKeys = [
  portal.id
  exchange.id
  publisher.id
  roster.id
  supervisor.id
  workflow.id
  examiner.id
  bootstrap.id
]
var roles = {
  sender: '69a216fc-b8fb-44d8-bc22-1f3c2cd27a39'
  receiver: '4f6d3b9b-027b-4f4c-9142-0e5a2a2247e0'
  blobReader: '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1'
  blobWriter: 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
  tableReader: '76199698-9eea-4c19-bc75-cec21354c6b6'
  tableWriter: '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3'
  acrPull: '7f951dda-4ed3-4680-a7ca-43fe172d538d'
  documentUser: 'a97b65f3-24c7-4388-baec-2e87135dc908'
}

var queueNames = [
  'cloud-taxpayer-case-commands'
  'cloud-taxpayer-case-results'
  'cloud-taxpayer-examiner-decisions'
  'cloud-taxpayer-claim-notifications'
  'cloud-taxpayer-fraud-authority-requests'
  'cloud-taxpayer-fraud-authority-replies'
  'cloud-taxpayer-verification-authority-requests'
  'cloud-taxpayer-verification-authority-replies'
]
resource queues 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' = [
  for (name, index) in queueNames: {
    parent: bus
    name: name
    properties: {
      lockDuration: 'PT1M'
      maxDeliveryCount: 10
      defaultMessageTimeToLive: 'P7D'
      deadLetteringOnMessageExpiration: true
      requiresDuplicateDetection: true
      duplicateDetectionHistoryTimeWindow: 'PT10M'
      requiresSession: contains([5, 7], index)
      enablePartitioning: false
      maxSizeInMegabytes: 1024
    }
  }
]
var queueGrants = [
  { queue: 0, principal: 1, role: roles.sender }
  { queue: 0, principal: 5, role: roles.receiver }
  { queue: 1, principal: 5, role: roles.sender }
  { queue: 1, principal: 1, role: roles.receiver }
  { queue: 2, principal: 6, role: roles.sender }
  { queue: 2, principal: 1, role: roles.receiver }
  { queue: 3, principal: 2, role: roles.sender }
  { queue: 3, principal: 6, role: roles.receiver }
  { queue: 4, principal: 1, role: roles.receiver }
  { queue: 5, principal: 1, role: roles.sender }
  { queue: 6, principal: 1, role: roles.receiver }
  { queue: 7, principal: 1, role: roles.sender }
]
resource queueRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for grant in queueGrants: {
    scope: queues[grant.queue]
    name: guid(queues[grant.queue].id, principalKeys[grant.principal], grant.role)
    properties: {
      principalId: principalIds[grant.principal]
      principalType: 'ServicePrincipal'
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', grant.role)
    }
  }
]

var tablePrefix = 'CloudTaxpayer'
var tableNames = [
  '${tablePrefix}CaseQueue'
  '${tablePrefix}ExaminerOutbox'
  '${tablePrefix}ExaminerClaims'
  '${tablePrefix}ExaminerNotifications'
  '${tablePrefix}SupervisorWorkbench'
]
resource projectionTables 'Microsoft.Storage/storageAccounts/tableServices/tables@2023-05-01' = [
  for name in tableNames: {
    parent: tables
    name: name
  }
]
var tableGrants = [
  { table: 0, principal: 5, role: roles.tableWriter }
  { table: 0, principal: 6, role: roles.tableReader }
  { table: 1, principal: 6, role: roles.tableWriter }
  { table: 2, principal: 6, role: roles.tableWriter }
  { table: 3, principal: 6, role: roles.tableWriter }
  { table: 4, principal: 4, role: roles.tableWriter }
  { table: 4, principal: 6, role: roles.tableWriter }
]
resource tableRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for grant in tableGrants: {
    scope: projectionTables[grant.table]
    name: guid(projectionTables[grant.table].id, principalKeys[grant.principal], grant.role)
    properties: {
      principalId: principalIds[grant.principal]
      principalType: 'ServicePrincipal'
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', grant.role)
    }
  }
]

var containerPrefix = 'cloudtaxpayer-'
var containerNames = [
  '${containerPrefix}snapshots'
  '${containerPrefix}assessments'
  '${containerPrefix}policies'
  '${containerPrefix}receipts'
  '${containerPrefix}authorizations'
  '${containerPrefix}commands'
  '${containerPrefix}quarantine'
  '${containerPrefix}examiner-submissions'
  '${containerPrefix}id-extractions'
]
resource containers 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = [
  for name in containerNames: {
    parent: blobs
    name: name
    properties: { publicAccess: 'None' }
  }
]
var blobGrants = [
  { container: 0, principal: 5, role: roles.blobReader }
  { container: 0, principal: 1, role: roles.blobWriter }
  { container: 1, principal: 5, role: roles.blobWriter }
  { container: 1, principal: 1, role: roles.blobReader }
  { container: 2, principal: 5, role: roles.blobWriter }
  { container: 2, principal: 1, role: roles.blobReader }
  { container: 3, principal: 5, role: roles.blobWriter }
  { container: 3, principal: 1, role: roles.blobReader }
  { container: 4, principal: 5, role: roles.blobReader }
  { container: 4, principal: 1, role: roles.blobWriter }
  { container: 5, principal: 5, role: roles.blobWriter }
  { container: 6, principal: 0, role: roles.blobWriter }
  { container: 6, principal: 1, role: roles.blobReader }
  { container: 6, principal: 6, role: roles.blobReader }
  { container: 7, principal: 2, role: roles.blobWriter }
  { container: 7, principal: 4, role: roles.blobWriter }
  { container: 7, principal: 6, role: roles.blobReader }
  { container: 8, principal: 0, role: roles.blobWriter }
  { container: 8, principal: 1, role: roles.blobReader }
]
resource blobRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for grant in blobGrants: {
    scope: containers[grant.container]
    name: guid(containers[grant.container].id, principalKeys[grant.principal], grant.role)
    properties: {
      principalId: principalIds[grant.principal]
      principalType: 'ServicePrincipal'
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', grant.role)
    }
  }
]

resource pullRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for principal in [0, 1, 2, 3, 4, 7]: {
    scope: registry
    name: guid(registry.id, principalKeys[principal], roles.acrPull)
    properties: {
      principalId: principalIds[principal]
      principalType: 'ServicePrincipal'
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.acrPull)
    }
  }
]
resource documentRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: documents
  name: guid(documents.id, portal.id, roles.documentUser)
  properties: {
    principalId: portal.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.documentUser)
  }
}

output tablePrefix string = tablePrefix
output protectedContainerPrefix string = containerPrefix
output quarantineContainer string = containerNames[6]
output queues object = {
  commands: queues[0].name
  results: queues[1].name
  decisions: queues[2].name
  notifications: queues[3].name
  fraudRequests: queues[4].name
  fraudReplies: queues[5].name
  verificationRequests: queues[6].name
  verificationReplies: queues[7].name
}
output identities object = {
  portal: { id: portal.id, clientId: portal.properties.clientId, principalId: portal.properties.principalId }
  exchange: { id: exchange.id, clientId: exchange.properties.clientId, principalId: exchange.properties.principalId }
  publisher: { id: publisher.id, clientId: publisher.properties.clientId, principalId: publisher.properties.principalId }
  roster: { id: roster.id, clientId: roster.properties.clientId, principalId: roster.properties.principalId }
  supervisor: { id: supervisor.id, clientId: supervisor.properties.clientId, principalId: supervisor.properties.principalId }
  workflow: { id: workflow.id, clientId: workflow.properties.clientId, principalId: workflow.properties.principalId }
  directory: { id: directory.id, clientId: directory.properties.clientId, principalId: directory.properties.principalId }
  bootstrap: { id: bootstrap.id, name: bootstrap.name, clientId: bootstrap.properties.clientId, principalId: bootstrap.properties.principalId }
}
