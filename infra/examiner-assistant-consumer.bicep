targetScope = 'resourceGroup'

@description('Backend consumer for the Examiner Assistant agent. It has its own identity and the column-limited filewize_cloud_examiner_assistant database role; it never shares the dispatcher or exchange identities. Starts stopped by default.')
param namePrefix string
param location string = resourceGroup().location
param environmentName string = '${namePrefix}-apps'
param registryName string
param serviceBusNamespaceName string
@description('Hired Examiner Assistant workload identity that signs requests to this consumer.')
param assistantWorkloadId string
param requestQueueName string = 'examiner-assistant-requests'
param replyQueueName string = 'examiner-assistant-replies'
@description('HTTPS origin of the examiner workbench, used for claim links in replies.')
param workbenchOrigin string
param image string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'
@description('Only enable after the digest exists in the approved registry.')
param configureRegistry bool = false
@description('Only start after the filewize_cloud_examiner_assistant database role exists.')
param runConsumer bool = false

var roles = {
  sender: '69a216fc-b8fb-44d8-bc22-1f3c2cd27a39'
  receiver: '4f6d3b9b-027b-4f4c-9142-0e5a2a2247e0'
  acrPull: '7f951dda-4ed3-4680-a7ca-43fe172d538d'
}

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
resource requests 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' existing = {
  parent: bus
  name: requestQueueName
}
resource replies 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' existing = {
  parent: bus
  name: replyQueueName
}

resource assistantIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-examiner-assistant-id'
  location: location
}

resource pullRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: registry
  name: guid(registry.id, assistantIdentity.id, roles.acrPull)
  properties: {
    principalId: assistantIdentity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.acrPull)
  }
}
resource receiveRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: requests
  name: guid(requests.id, assistantIdentity.id, roles.receiver)
  properties: {
    principalId: assistantIdentity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.receiver)
  }
}
resource sendRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: replies
  name: guid(replies.id, assistantIdentity.id, roles.sender)
  properties: {
    principalId: assistantIdentity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.sender)
  }
}

var approvedRegistry = startsWith(toLower(image), '${toLower(registry.properties.loginServer)}/')
var immutableImage = contains(image, '@sha256:') && length(last(split(image, '@sha256:'))) == 64
var placeholderImage = image == 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'
var checkedImage = configureRegistry ? (approvedRegistry && immutableImage ? image : fail('The Examiner Assistant consumer image must use an immutable digest from the approved registry.')) : (placeholderImage && !runConsumer ? image : fail('The placeholder must remain stopped with no registry configured.'))
var settings = {
  AZURE_CLIENT_ID: assistantIdentity.properties.clientId
  FILEWIZE_TENANT_ID: tenant().tenantId
  FILEWIZE_DATABASE_HOST: databaseServer.properties.fullyQualifiedDomainName
  FILEWIZE_DATABASE_NAME: 'filewize'
  FILEWIZE_DATABASE_USER: 'filewize_cloud_examiner_assistant'
  FILEWIZE_DATABASE_IDENTITY_CLIENT_ID: assistantIdentity.properties.clientId
  FILEWIZE_SERVICEBUS_NAMESPACE: '${serviceBusNamespaceName}.servicebus.windows.net'
  FILEWIZE_EXAMINER_ASSISTANT_ENABLED: 'true'
  FILEWIZE_WORKBENCH_ORIGIN: workbenchOrigin
}

resource consumerApp 'Microsoft.App/containerApps@2024-03-01' = {
  name: '${namePrefix}-exam-asst'
  location: location
  dependsOn: [pullRole, receiveRole, sendRole]
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${assistantIdentity.id}': {} }
  }
  properties: {
    managedEnvironmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: union(
      { activeRevisionsMode: 'Single' },
      configureRegistry ? {
        registries: [{ server: registry.properties.loginServer, identity: assistantIdentity.id }]
      } : {}
    )
    template: {
      containers: [
        {
          name: 'examiner-assistant'
          image: checkedImage
          command: configureRegistry ? [
            'filewize'
            'examiner-exchange'
            '--watch'
            '--workload-id'
            assistantWorkloadId
            '--authority-requests'
            requestQueueName
            '--authority-replies'
            replyQueueName
            '--managed-identity-client-id'
            assistantIdentity.properties.clientId
          ] : []
          resources: { cpu: json('0.25'), memory: '0.5Gi' }
          env: map(items(settings), pair => { name: pair.key, value: string(pair.value) })
        }
      ]
      scale: { minReplicas: runConsumer ? 1 : 0, maxReplicas: 1 }
    }
  }
}

output assistantPrincipalId string = assistantIdentity.properties.principalId
output assistantClientId string = assistantIdentity.properties.clientId
output consumerName string = consumerApp.name
