targetScope = 'resourceGroup'

@description('Verification tool MCP server, fronted by a Foundry Toolbox. Reuses the dispatcher identity, so it needs no new database role or role assignment (the dispatcher already holds the blob reader and tamper-endpoint invoker roles).')
param namePrefix string
param location string = resourceGroup().location
param environmentName string = '${namePrefix}-apps'
param registryName string
@description('Immutable digest from the approved registry, e.g. <registry>.azurecr.io/filewize-dispatcher@sha256:<64 hex>.')
param image string
@description('Entra application ID URI the Toolbox requests tokens for, e.g. api://<app-id>.')
param audience string
@description('Service principal object ids allowed to call the tools (token oid claim).')
param callerObjectIds array
@description('JSON object keyed by role; only Verification is used.')
param agentWorkloads object
param operationsOwnerObjectId string
@description('Pinned Azure ML managed-online-endpoint scoring URL for the document-tampering model; the same value the dispatcher uses.')
param documentTamperingEndpointUrl string
@description('Blob account URL holding the protected containers, e.g. https://<account>.blob.core.windows.net/.')
param blobAccountUrl string
param protectedContainerPrefix string = 'cloudtaxpayer-'
param quarantineContainer string = 'cloudtaxpayer-quarantine'
param port int = 8000

resource environment 'Microsoft.App/managedEnvironments@2024-03-01' existing = {
  name: environmentName
}
resource databaseServer 'Microsoft.DBforPostgreSQL/flexibleServers@2024-08-01' existing = {
  name: '${namePrefix}-pg'
}
resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = {
  name: registryName
}
resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: '${namePrefix}-dispatcher-id'
}

var approvedRegistry = startsWith(toLower(image), '${toLower(registry.properties.loginServer)}/')
var immutableImage = contains(image, '@sha256:') && length(last(split(image, '@sha256:'))) == 64
var checkedImage = approvedRegistry && immutableImage ? image : fail('The image must use an immutable digest from the approved registry.')
var settings = {
  AZURE_CLIENT_ID: identity.properties.clientId
  FILEWIZE_TENANT_ID: tenant().tenantId
  FILEWIZE_DATABASE_HOST: databaseServer.properties.fullyQualifiedDomainName
  FILEWIZE_DATABASE_NAME: 'filewize'
  FILEWIZE_DATABASE_USER: 'filewize_cloud_dispatcher'
  FILEWIZE_DATABASE_IDENTITY_CLIENT_ID: identity.properties.clientId
  FILEWIZE_AGENT_WORKLOADS: string(agentWorkloads)
  FILEWIZE_AGENT_OPERATIONS_OWNER: operationsOwnerObjectId
  FILEWIZE_VERIFICATION_MCP_AUDIENCE: audience
  FILEWIZE_VERIFICATION_MCP_CALLER_OBJECT_IDS: string(callerObjectIds)
  FILEWIZE_DOCUMENT_TAMPERING_ENDPOINT_URL: documentTamperingEndpointUrl
  FILEWIZE_EXCHANGE_ACCOUNT_URL: blobAccountUrl
  FILEWIZE_BLOB_ACCOUNT_URL: blobAccountUrl
  FILEWIZE_PROTECTED_CONTAINER_PREFIX: protectedContainerPrefix
  FILEWIZE_QUARANTINE_CONTAINER: quarantineContainer
  // Unlike fraud-mcp: the synthetic document-completeness and mock proofing paths are simulation-gated, exactly as on the dispatcher.
  FILEWIZE_SIMULATION_ENABLED: 'true'
}

resource app 'Microsoft.App/containerApps@2024-03-01' = {
  name: '${namePrefix}-verification-mcp'
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identity.id}': {} }
  }
  properties: {
    managedEnvironmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: port
        transport: 'http'
        allowInsecure: false
      }
      registries: [{ server: registry.properties.loginServer, identity: identity.id }]
    }
    template: {
      containers: [
        {
          name: 'verification-mcp'
          image: checkedImage
          command: ['filewize', 'verification-mcp', '--port', string(port)]
          resources: { cpu: json('0.25'), memory: '0.5Gi' }
          env: map(items(settings), pair => { name: pair.key, value: string(pair.value) })
          probes: [
            { type: 'Readiness', httpGet: { path: '/healthz', port: port } }
          ]
        }
      ]
      scale: { minReplicas: 1, maxReplicas: 1 }
    }
  }
}

output endpoint string = 'https://${app.properties.configuration.ingress.fqdn}'
