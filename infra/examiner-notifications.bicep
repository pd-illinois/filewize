targetScope = 'resourceGroup'

@description('Examiner notification queue and the narrow grants it requires.')
param storageAccountName string
param serviceBusNamespaceName string
param examinerIdentityName string
param localPrincipalId string
@allowed(['User', 'ServicePrincipal'])
param localPrincipalType string = 'ServicePrincipal'
param queueName string = 'examiner-claim-notifications'

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: storageAccountName
}
resource blobs 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' existing = {
  parent: storage
  name: 'default'
}
resource submissions 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobs
  name: 'examiner-submissions'
  properties: { publicAccess: 'None' }
}
resource quarantine 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' existing = {
  parent: blobs
  name: 'quarantine'
}
resource tables 'Microsoft.Storage/storageAccounts/tableServices@2023-05-01' existing = {
  parent: storage
  name: 'default'
}
resource claimTables 'Microsoft.Storage/storageAccounts/tableServices/tables@2023-05-01' = [
  for table in ['ExaminerClaims', 'ExaminerNotifications']: {
    parent: tables
    name: table
  }
]
resource bus 'Microsoft.ServiceBus/namespaces@2024-01-01' existing = {
  name: serviceBusNamespaceName
}
resource notifications 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' = {
  parent: bus
  name: queueName
  properties: {
    lockDuration: 'PT1M'
    maxDeliveryCount: 10
    defaultMessageTimeToLive: 'P7D'
    deadLetteringOnMessageExpiration: true
    requiresDuplicateDetection: true
    duplicateDetectionHistoryTimeWindow: 'PT10M'
    enablePartitioning: false
    maxSizeInMegabytes: 1024
  }
}
resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: examinerIdentityName
}
var roles = {
  sender: '69a216fc-b8fb-44d8-bc22-1f3c2cd27a39'
  receiver: '4f6d3b9b-027b-4f4c-9142-0e5a2a2247e0'
  blobReader: '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1'
  blobWriter: 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
  tableWriter: '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3'
}
resource publisher 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: notifications
  name: guid(notifications.id, localPrincipalId, roles.sender)
  properties: {
    principalId: localPrincipalId
    principalType: localPrincipalType
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.sender)
  }
}
resource receiver 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: notifications
  name: guid(notifications.id, identity.id, roles.receiver)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.receiver)
  }
}
resource submissionWriter 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: submissions
  name: guid(submissions.id, localPrincipalId, roles.blobWriter)
  properties: {
    principalId: localPrincipalId
    principalType: localPrincipalType
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.blobWriter)
  }
}
resource submissionReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: submissions
  name: guid(submissions.id, identity.id, roles.blobReader)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.blobReader)
  }
}
resource documentReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: quarantine
  name: guid(quarantine.id, identity.id, roles.blobReader)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.blobReader)
  }
}
resource tableWriters 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for (table, index) in ['ExaminerClaims', 'ExaminerNotifications']: {
    scope: claimTables[index]
    name: guid(claimTables[index].id, identity.id, roles.tableWriter)
    properties: {
      principalId: identity.properties.principalId
      principalType: 'ServicePrincipal'
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.tableWriter)
    }
  }
]

output queueName string = notifications.name
output examinerPrincipalId string = identity.properties.principalId
output examinerApplicationId string = identity.properties.clientId
