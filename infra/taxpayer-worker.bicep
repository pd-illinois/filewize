targetScope = 'resourceGroup'

@description('Worker Container App without ingress. Stays on the placeholder image until an image digest is supplied.')
param namePrefix string
param location string = resourceGroup().location
@description('Existing Container Apps environment to reuse.')
param environmentName string = '${namePrefix}-apps'
@allowed(['exchange', 'publisher', 'supervisor'])
param workerRole string
param registryName string
param protectedStorageAccountName string
param serviceBusNamespaceName string
param taxpayerApiClientId string
param workforceApiClientId string
param supervisorProjectId string
param image string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'
@description('Only enable after the initial registry-free app exists and AcrPull is verified.')
param configureRegistry bool = false
@description('Only start after the database, identities, queues and dependencies are verified.')
param runWorker bool = false

resource environment 'Microsoft.App/managedEnvironments@2024-03-01' existing = {
  name: environmentName
}
resource exchangeIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: '${namePrefix}-exchange-id'
}
resource publisherIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: '${namePrefix}-publisher-id'
}
resource supervisorIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: '${namePrefix}-supervisor-id'
}
resource directoryIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: '${namePrefix}-directory-id'
}
resource databaseServer 'Microsoft.DBforPostgreSQL/flexibleServers@2024-08-01' existing = {
  name: '${namePrefix}-pg'
}
resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = {
  name: registryName
}
resource protectedStorage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: protectedStorageAccountName
}

var workerIdentityIds = {
  exchange: exchangeIdentity.id
  publisher: publisherIdentity.id
  supervisor: supervisorIdentity.id
}
var workerClientIds = {
  exchange: exchangeIdentity.properties.clientId
  publisher: publisherIdentity.properties.clientId
  supervisor: supervisorIdentity.properties.clientId
}
var workerCommands = {
  exchange: 'exchange'
  publisher: 'examiner-publish'
  supervisor: 'supervisor-sync'
}
var workerIdentityId = workerIdentityIds[workerRole]
var workerClientId = workerClientIds[workerRole]
var approvedRegistry = startsWith(toLower(image), '${toLower(registry.properties.loginServer)}/')
var immutableImage = contains(image, '@sha256:') && length(last(split(image, '@sha256:'))) == 64
var placeholderImage = image == 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'
var checkedImage = configureRegistry ? (approvedRegistry && immutableImage ? image : fail('The worker image must use an immutable digest from the approved registry.')) : (placeholderImage && !runWorker ? image : fail('The placeholder must remain stopped with no registry configured.'))
var identities = union(
  { '${workerIdentityId}': {} },
  workerRole == 'supervisor' ? { '${directoryIdentity.id}': {} } : {}
)
var settings = {
  AZURE_CLIENT_ID: workerClientId
  FILEWIZE_TENANT_ID: tenant().tenantId
  FILEWIZE_API_CLIENT_ID: taxpayerApiClientId
  FILEWIZE_WORKFORCE_CLIENT_ID: workforceApiClientId
  FILEWIZE_SUPERVISOR_PROJECT_ID: supervisorProjectId
  FILEWIZE_DATABASE_HOST: databaseServer.properties.fullyQualifiedDomainName
  FILEWIZE_DATABASE_NAME: 'filewize'
  FILEWIZE_DATABASE_USER: 'filewize_cloud_${workerRole}'
  FILEWIZE_DATABASE_IDENTITY_CLIENT_ID: workerClientId
  FILEWIZE_EXCHANGE_ACCOUNT_URL: protectedStorage.properties.primaryEndpoints.blob
  FILEWIZE_PROTECTED_CONTAINER_PREFIX: 'cloudtaxpayer-'
  FILEWIZE_TABLE_ACCOUNT_URL: protectedStorage.properties.primaryEndpoints.table
  FILEWIZE_TABLE_PREFIX: 'CloudTaxpayer'
  FILEWIZE_SERVICEBUS_NAMESPACE: '${serviceBusNamespaceName}.servicebus.windows.net'
  FILEWIZE_COMMAND_QUEUE: 'cloud-taxpayer-case-commands'
  FILEWIZE_RESULT_QUEUE: 'cloud-taxpayer-case-results'
  FILEWIZE_EXAMINER_QUEUE: 'cloud-taxpayer-examiner-decisions'
  FILEWIZE_EXAMINER_NOTIFICATION_QUEUE: 'cloud-taxpayer-claim-notifications'
  FILEWIZE_SIMULATION_ENABLED: 'false'
}
var directorySettings = workerRole == 'supervisor' ? {
  FILEWIZE_DIRECTORY_IDENTITY_CLIENT_ID: directoryIdentity.properties.clientId
} : {}

resource workerApp 'Microsoft.App/containerApps@2024-03-01' = {
  name: '${namePrefix}-${workerRole}'
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: identities
  }
  properties: {
    managedEnvironmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: union(
      { activeRevisionsMode: 'Single' },
      configureRegistry ? {
        registries: [{ server: registry.properties.loginServer, identity: workerIdentityId }]
      } : {}
    )
    template: {
      containers: [
        {
          name: workerRole
          image: checkedImage
          command: configureRegistry ? ['filewize', workerCommands[workerRole], '--watch'] : []
          resources: { cpu: json('0.25'), memory: '0.5Gi' }
          env: map(
            items(union(settings, directorySettings)),
            pair => { name: pair.key, value: string(pair.value) }
          )
        }
      ]
      scale: { minReplicas: runWorker ? 1 : 0, maxReplicas: 1 }
    }
  }
}

output workerName string = workerApp.name
