targetScope = 'resourceGroup'

@description('Durable portal-to-agent dispatcher: sends case references to hosted agents and runs their Service Bus authority consumers. Starts stopped by default.')
param namePrefix string
param location string = resourceGroup().location
param environmentName string = '${namePrefix}-apps'
param registryName string
param serviceBusNamespaceName string
param foundryAccountName string
param foundryProjectName string
@description('Public Foundry project endpoint, e.g. https://<account>.services.ai.azure.com/api/projects/<project>.')
param foundryProjectEndpoint string
@description('JSON object keyed by role, for example {"FraudScoring":"<guid>","Verification":"<guid>"}.')
param agentWorkloads object
@description('JSON object keyed by role with the deployed Foundry agent name.')
param agentNames object
@description('Object id recorded as the operations owner; defaults to the dispatcher identity.')
param operationsOwnerObjectId string = ''
param image string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'
@description('Only enable after the digest exists in the approved registry.')
param configureRegistry bool = false
@description('Only start after the database role and queue roles are verified.')
param runWorker bool = false
@secure()
@description('Teams Workflows webhook URL for agent receipts. Pass only at deploy time; never commit it. Leave empty to disable receipts.')
param receiptWebhookUrl string = ''

var roles = {
  sender: '69a216fc-b8fb-44d8-bc22-1f3c2cd27a39'
  receiver: '4f6d3b9b-027b-4f4c-9142-0e5a2a2247e0'
  acrPull: '7f951dda-4ed3-4680-a7ca-43fe172d538d'
  foundryUser: '53ca6127-db72-4b80-b1b0-d745d6d5456d'
}
var requestQueues = ['fraud-hired-authority-requests', 'verification-authority-requests']
var replyQueues = ['fraud-hired-authority-replies', 'verification-authority-replies']

resource environment 'Microsoft.App/managedEnvironments@2024-03-01' existing = {
  name: environmentName
}
resource databaseServer 'Microsoft.DBforPostgreSQL/flexibleServers@2024-08-01' existing = {
  name: '${namePrefix}-pg'
}
resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = {
  name: registryName
}
resource bus 'Microsoft.ServiceBus/namespaces@2024-01-01' existing = {
  name: serviceBusNamespaceName
}
resource foundryAccount 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: foundryAccountName
}
resource foundryProject 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' existing = {
  parent: foundryAccount
  name: foundryProjectName
}
resource requests 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' existing = [
  for name in requestQueues: {
    parent: bus
    name: name
  }
]
resource replies 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' existing = [
  for name in replyQueues: {
    parent: bus
    name: name
  }
]

resource dispatcherIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-dispatcher-id'
  location: location
}

resource pullRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: registry
  name: guid(registry.id, dispatcherIdentity.id, roles.acrPull)
  properties: {
    principalId: dispatcherIdentity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.acrPull)
  }
}
resource foundryRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: foundryProject
  name: guid(foundryProject.id, dispatcherIdentity.id, roles.foundryUser)
  properties: {
    principalId: dispatcherIdentity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.foundryUser)
  }
}
resource receiveRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for (name, index) in requestQueues: {
    scope: requests[index]
    name: guid(requests[index].id, dispatcherIdentity.id, roles.receiver)
    properties: {
      principalId: dispatcherIdentity.properties.principalId
      principalType: 'ServicePrincipal'
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.receiver)
    }
  }
]
resource sendRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for (name, index) in replyQueues: {
    scope: replies[index]
    name: guid(replies[index].id, dispatcherIdentity.id, roles.sender)
    properties: {
      principalId: dispatcherIdentity.properties.principalId
      principalType: 'ServicePrincipal'
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.sender)
    }
  }
]

var approvedRegistry = startsWith(toLower(image), '${toLower(registry.properties.loginServer)}/')
var immutableImage = contains(image, '@sha256:') && length(last(split(image, '@sha256:'))) == 64
var placeholderImage = image == 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'
var checkedImage = configureRegistry ? (approvedRegistry && immutableImage ? image : fail('The dispatcher image must use an immutable digest from the approved registry.')) : (placeholderImage && !runWorker ? image : fail('The placeholder must remain stopped with no registry configured.'))
var settings = {
  AZURE_CLIENT_ID: dispatcherIdentity.properties.clientId
  FILEWIZE_TENANT_ID: tenant().tenantId
  FILEWIZE_DATABASE_HOST: databaseServer.properties.fullyQualifiedDomainName
  FILEWIZE_DATABASE_NAME: 'filewize'
  FILEWIZE_DATABASE_USER: 'filewize_cloud_dispatcher'
  FILEWIZE_DATABASE_IDENTITY_CLIENT_ID: dispatcherIdentity.properties.clientId
  FILEWIZE_SERVICEBUS_NAMESPACE: '${serviceBusNamespaceName}.servicebus.windows.net'
  FILEWIZE_AGENT_ROUTE_MODE: 'hosted_instance'
  FILEWIZE_FOUNDRY_PROJECT_ENDPOINT: foundryProjectEndpoint
  FILEWIZE_AGENT_WORKLOADS: string(agentWorkloads)
  FILEWIZE_AGENT_NAMES: string(agentNames)
  FILEWIZE_AGENT_OPERATIONS_OWNER: empty(operationsOwnerObjectId) ? dispatcherIdentity.properties.principalId : operationsOwnerObjectId
  FILEWIZE_SIMULATION_ENABLED: 'false'
}

var receiptsEnabled = !empty(receiptWebhookUrl)
var receiptEnv = receiptsEnabled ? [
  { name: 'FILEWIZE_AGENT_RECEIPTS_ENABLED', value: 'true' }
  { name: 'FILEWIZE_AGENT_RECEIPT_WEBHOOK_URL', secretRef: 'receipt-webhook-url' }
] : []

resource dispatcherApp 'Microsoft.App/containerApps@2024-03-01' = {
  name: '${namePrefix}-dispatcher'
  location: location
  dependsOn: [pullRole, foundryRole, receiveRoles, sendRoles]
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${dispatcherIdentity.id}': {} }
  }
  properties: {
    managedEnvironmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: union(
      { activeRevisionsMode: 'Single' },
      receiptsEnabled ? { secrets: [{ name: 'receipt-webhook-url', value: receiptWebhookUrl }] } : {},
      configureRegistry ? {
        registries: [{ server: registry.properties.loginServer, identity: dispatcherIdentity.id }]
      } : {}
    )
    template: {
      containers: [
        {
          name: 'dispatcher'
          image: checkedImage
          command: configureRegistry ? ['filewize', 'agent-dispatch'] : []
          resources: { cpu: json('0.25'), memory: '0.5Gi' }
          env: concat(map(items(settings), pair => { name: pair.key, value: string(pair.value) }), receiptEnv)
        }
      ]
      scale: { minReplicas: runWorker ? 1 : 0, maxReplicas: 1 }
    }
  }
}

output dispatcherPrincipalId string = dispatcherIdentity.properties.principalId
output dispatcherClientId string = dispatcherIdentity.properties.clientId
output workerName string = dispatcherApp.name
