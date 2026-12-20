targetScope = 'resourceGroup'

@description('Portal Container App. Stays on the placeholder image with no registry until an image digest is supplied.')
param namePrefix string
param location string = resourceGroup().location
@description('Existing Container Apps environment to reuse.')
param environmentName string = '${namePrefix}-apps'
param registryName string
param protectedStorageAccountName string
param serviceBusNamespaceName string
param documentAccountName string
param taxpayerApiClientId string
@description('Use the existing supervisor scope when the hosted Workbench uses it.')
param supervisorProjectId string = ''
@description('Use the placeholder until the registry and identity have been configured.')
param image string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'
@description('Only enable after the initial registry-free app exists and AcrPull is verified.')
param configureRegistry bool = false
@description('Only enable after the real image, database, identity and redirect are verified.')
param enableIngress bool = false

resource environment 'Microsoft.App/managedEnvironments@2024-03-01' existing = {
  name: environmentName
}
resource portalIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: '${namePrefix}-portal-id'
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
resource documentAccount 'Microsoft.CognitiveServices/accounts@2023-05-01' existing = {
  name: documentAccountName
}

var portalName = '${namePrefix}-portal'
var portalOrigin = 'https://${portalName}.${environment.properties.defaultDomain}'
var approvedRegistry = startsWith(toLower(image), '${toLower(registry.properties.loginServer)}/')
var immutableImage = contains(image, '@sha256:') && length(last(split(image, '@sha256:'))) == 64
var placeholderImage = image == 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'
var checkedImage = configureRegistry ? (approvedRegistry && immutableImage ? image : fail('The portal image must use an immutable digest from the approved registry.')) : (placeholderImage && !enableIngress ? image : fail('The placeholder must have ingress disabled and no registry configured.'))
var settings = union({
  AZURE_CLIENT_ID: portalIdentity.properties.clientId
  FILEWIZE_TENANT_ID: tenant().tenantId
  FILEWIZE_API_CLIENT_ID: taxpayerApiClientId
  FILEWIZE_PORTAL_ORIGIN: portalOrigin
  FILEWIZE_DATABASE_HOST: databaseServer.properties.fullyQualifiedDomainName
  FILEWIZE_DATABASE_NAME: 'filewize'
  FILEWIZE_DATABASE_USER: 'filewize_cloud_portal'
  FILEWIZE_DATABASE_IDENTITY_CLIENT_ID: portalIdentity.properties.clientId
  FILEWIZE_BLOB_ACCOUNT_URL: protectedStorage.properties.primaryEndpoints.blob
  FILEWIZE_QUARANTINE_CONTAINER: 'cloudtaxpayer-quarantine'
  FILEWIZE_DOCUMENT_INTELLIGENCE_ENDPOINT: documentAccount.properties.endpoint
  FILEWIZE_SERVICEBUS_NAMESPACE: '${serviceBusNamespaceName}.servicebus.windows.net'
  FILEWIZE_COMMAND_QUEUE: 'cloud-taxpayer-case-commands'
  FILEWIZE_RESULT_QUEUE: 'cloud-taxpayer-case-results'
  FILEWIZE_SIMULATION_ENABLED: 'false'
  FILEWIZE_VERIFICATION_MOCK_PROOFING_ENABLED: 'false'
}, empty(supervisorProjectId) ? {} : {
  FILEWIZE_SUPERVISOR_PROJECT_ID: supervisorProjectId
})
var configuration = union(
  { activeRevisionsMode: 'Single' },
  configureRegistry ? {
    registries: [{ server: registry.properties.loginServer, identity: portalIdentity.id }]
  } : {},
  enableIngress ? {
    ingress: { external: true, targetPort: 8000, allowInsecure: false }
  } : {}
)

resource portal 'Microsoft.App/containerApps@2024-03-01' = {
  name: portalName
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${portalIdentity.id}': {} }
  }
  properties: {
    managedEnvironmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: configuration
    template: {
      containers: [
        {
          name: 'taxpayer'
          image: checkedImage
          resources: { cpu: json('0.25'), memory: '0.5Gi' }
          env: map(items(settings), pair => { name: pair.key, value: string(pair.value) })
          probes: configureRegistry ? [
            {
              type: 'Liveness'
              httpGet: { path: '/health/live', port: 8000, scheme: 'HTTP' }
              initialDelaySeconds: 10
              periodSeconds: 30
            }
            {
              type: 'Readiness'
              httpGet: { path: '/health/ready', port: 8000, scheme: 'HTTP' }
              initialDelaySeconds: 10
              periodSeconds: 15
            }
          ] : []
        }
      ]
      scale: { minReplicas: enableIngress ? 1 : 0, maxReplicas: 1 }
    }
  }
}

output intendedPortalOrigin string = portalOrigin
