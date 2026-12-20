targetScope = 'resourceGroup'

@description('Existing Filewize Service Bus namespace.')
@minLength(1)
param namespaceName string

@description('Hired Examiner Assistant instance identity. Leave empty until the agent is hired; it then gets send on requests and receive on replies only.')
param hiredPrincipalId string = ''

@description('Identity that runs the backend authority-exchange for the Examiner Assistant role. Leave empty to grant it separately: receive on requests, send on replies.')
param backendPrincipalId string = ''

@allowed(['ServicePrincipal', 'User', 'Group'])
param backendPrincipalType string = 'ServicePrincipal'

resource bus 'Microsoft.ServiceBus/namespaces@2024-01-01' existing = {
  name: namespaceName
}

// Short TTL matches the 15 s request window: a late request is dropped, never replayed.
resource requests 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' = {
  parent: bus
  name: 'examiner-assistant-requests'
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
  name: 'examiner-assistant-replies'
  properties: {
    defaultMessageTimeToLive: 'PT1M'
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

resource agentRequestSender 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(hiredPrincipalId)) {
  scope: requests
  name: guid(requests.id, hiredPrincipalId, senderRole)
  properties: {
    principalId: hiredPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: senderRole
  }
}

resource agentReplyReceiver 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(hiredPrincipalId)) {
  scope: replies
  name: guid(replies.id, hiredPrincipalId, receiverRole)
  properties: {
    principalId: hiredPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: receiverRole
  }
}

resource backendRequestReceiver 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(backendPrincipalId)) {
  scope: requests
  name: guid(requests.id, backendPrincipalId, receiverRole)
  properties: {
    principalId: backendPrincipalId
    principalType: backendPrincipalType
    roleDefinitionId: receiverRole
  }
}

resource backendReplySender 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(backendPrincipalId)) {
  scope: replies
  name: guid(replies.id, backendPrincipalId, senderRole)
  properties: {
    principalId: backendPrincipalId
    principalType: backendPrincipalType
    roleDefinitionId: senderRole
  }
}

output requestQueue string = requests.name
output replyQueue string = replies.name
