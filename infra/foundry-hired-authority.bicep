targetScope = 'resourceGroup'

param namespaceName string
param foundryAccountName string
param hiredPrincipalId string
param operatorPrincipalId string
@allowed(['User', 'ServicePrincipal', 'Group'])
param operatorPrincipalType string = 'User'
param responsesRoleDefinitionId string

resource bus 'Microsoft.ServiceBus/namespaces@2024-01-01' existing = {
  name: namespaceName
}
resource foundry 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: foundryAccountName
}

// Fresh scopes prevent cached retired-default grants from crossing the identity rotation.
resource requests 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' = {
  parent: bus
  name: 'fraud-hired-authority-requests'
  properties: {
    defaultMessageTimeToLive: 'PT1M'
    requiresDuplicateDetection: true
    duplicateDetectionHistoryTimeWindow: 'PT10M'
    requiresSession: false
    enablePartitioning: false
  }
}
resource replies 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' = {
  parent: bus
  name: 'fraud-hired-authority-replies'
  properties: {
    defaultMessageTimeToLive: 'PT1M'
    requiresDuplicateDetection: true
    duplicateDetectionHistoryTimeWindow: 'PT10M'
    requiresSession: true
    enablePartitioning: false
  }
}

var sender = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '69a216fc-b8fb-44d8-bc22-1f3c2cd27a39')
var receiver = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '4f6d3b9b-027b-4f4c-9142-0e5a2a2247e0')

resource agentSender 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: requests
  name: guid(requests.id, hiredPrincipalId, sender)
  properties: {
    principalId: hiredPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: sender
  }
}
resource operatorReceiver 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: requests
  name: guid(requests.id, operatorPrincipalId, receiver)
  properties: {
    principalId: operatorPrincipalId
    principalType: operatorPrincipalType
    roleDefinitionId: receiver
  }
}
resource agentReceiver 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: replies
  name: guid(replies.id, hiredPrincipalId, receiver)
  properties: {
    principalId: hiredPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: receiver
  }
}
resource operatorSender 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: replies
  name: guid(replies.id, operatorPrincipalId, sender)
  properties: {
    principalId: operatorPrincipalId
    principalType: operatorPrincipalType
    roleDefinitionId: sender
  }
}
resource modelInvoker 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: foundry
  name: guid(foundry.id, hiredPrincipalId, responsesRoleDefinitionId)
  properties: {
    principalId: hiredPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: responsesRoleDefinitionId
  }
}

output requestQueue string = requests.name
output replyQueue string = replies.name
