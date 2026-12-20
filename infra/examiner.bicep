targetScope = 'resourceGroup'

param name string
param location string = resourceGroup().location
param environmentName string
param identityName string
param registryName string
@minLength(1)
param image string
param exchangeSettings object
param workforceApiClientId string
param workforceSpaClientId string
@description('Postgres FQDN. Leave empty to run the examiner service without the Claim journey tab.')
param databaseHost string = ''
param databaseName string = 'filewize'
@description('Read-only role created by filewize.cloud.bootstrap --examiner-journey-principal-id.')
param databaseUser string = 'filewize_cloud_examiner_journey'
@description('Entra object id to display name for journey personas (synthetic demo names).')
param journeyPersonas object = {}

var journeySettings = empty(databaseHost) ? {} : {
  FILEWIZE_DATABASE_HOST: databaseHost
  FILEWIZE_DATABASE_NAME: databaseName
  FILEWIZE_DATABASE_USER: databaseUser
  FILEWIZE_DATABASE_IDENTITY_CLIENT_ID: identity.properties.clientId
  FILEWIZE_JOURNEY_DASHBOARD_ENABLED: 'true'
  FILEWIZE_JOURNEY_PERSONAS: string(journeyPersonas)
}

resource environment 'Microsoft.App/managedEnvironments@2024-03-01' existing = {
  name: environmentName
}
resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: identityName
}
resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = {
  name: registryName
}
resource examiner 'Microsoft.App/containerApps@2024-03-01' = {
  name: name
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
      ingress: { external: true, targetPort: 8000, allowInsecure: false }
      registries: [{ server: registry.properties.loginServer, identity: identity.id }]
    }
    template: {
      containers: [
        {
          name: 'examiner'
          image: image
          resources: { cpu: json('0.25'), memory: '0.5Gi' }
          env: map(
            items(union(exchangeSettings, journeySettings, {
              AZURE_CLIENT_ID: identity.properties.clientId
              FILEWIZE_WORKFORCE_CLIENT_ID: workforceApiClientId
              FILEWIZE_WORKFORCE_SPA_CLIENT_ID: workforceSpaClientId
            })),
            pair => { name: pair.key, value: string(pair.value) }
          )
          probes: [
            {
              type: 'Liveness'
              httpGet: { path: '/health/live', port: 8000, scheme: 'HTTP' }
              initialDelaySeconds: 10
              periodSeconds: 30
            }
          ]
        }
      ]
      scale: { minReplicas: 1, maxReplicas: 1 }
    }
  }
}

output host string = examiner.properties.configuration.ingress.fqdn
