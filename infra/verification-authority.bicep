targetScope = 'resourceGroup'

@description('Existing Filewize Service Bus namespace.')
@minLength(1)
param namespaceName string

@description('Active Verification agent instance identity principal ID.')
@minLength(36)
@maxLength(36)
param hiredPrincipalId string

resource bus 'Microsoft.ServiceBus/namespaces@2024-01-01' existing = {
  name: namespaceName
}

resource requests 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' = {
  parent: bus
  name: 'verification-authority-requests'
  properties: {
    requiresDuplicateDetection: true
    duplicateDetectionHistoryTimeWindow: 'PT10M'
    requiresSession: false
    enablePartitioning: false
  }
}

resource replies 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' = {
  parent: bus
  name: 'verification-authority-replies'
  properties: {
    requiresDuplicateDetection: true
    duplicateDetectionHistoryTimeWindow: 'PT10M'
    requiresSession: true
    enablePartitioning: false
  }
}

var senderRole = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  '69a216fc-b8fb-44d8-bc22-1f3c2cd27a39'
)
var receiverRole = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  '4f6d3b9b-027b-4f4c-9142-0e5a2a2247e0'
)

resource agentRequestSender 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: requests
  name: guid(requests.id, hiredPrincipalId, senderRole)
  properties: {
    principalId: hiredPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: senderRole
  }
}

resource agentReplyReceiver 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: replies
  name: guid(replies.id, hiredPrincipalId, receiverRole)
  properties: {
    principalId: hiredPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: receiverRole
  }
}

output requestQueueId string = requests.id
output replyQueueId string = replies.id
