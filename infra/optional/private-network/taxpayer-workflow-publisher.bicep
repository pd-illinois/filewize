targetScope = 'resourceGroup'

@description('Optional private-network variant. Manual job that publishes code to the private Function App.')
@minLength(3)
@maxLength(16)
param namePrefix string
param location string = resourceGroup().location
param registryName string
param workflowAppName string
@description('Verified IPv4 address of the Function App private endpoint.')
param workflowPrivateIp string
@description('SHA-256 of the workflow package baked into the verified publisher image.')
@minLength(64)
@maxLength(64)
param workflowPackageSha256 string
@description('Immutable digest of the verified publisher image in the approved registry.')
param image string

resource environment 'Microsoft.App/managedEnvironments@2024-03-01' existing = {
  name: '${namePrefix}-apps'
}
resource network 'Microsoft.Network/virtualNetworks@2024-05-01' existing = {
  name: '${namePrefix}-vnet'
}
resource privateEndpointsSubnet 'Microsoft.Network/virtualNetworks/subnets@2024-05-01' existing = {
  parent: network
  name: 'private-endpoints'
}
resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = {
  name: registryName
}
resource workflow 'Microsoft.Web/sites@2024-04-01' existing = {
  name: workflowAppName
}

resource publisher 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-workflow-publish-id'
  location: location
}

@description('Publish access is powerful: it permits code execution using the Function App identity.')
resource publishRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(resourceGroup().id, 'filewize-workflow-publisher-v1')
  properties: {
    roleName: '${namePrefix}-Workflow-Publisher'
    description: 'Publish workflow code; assignment must be scoped to the isolated Function App.'
    type: 'CustomRole'
    assignableScopes: [resourceGroup().id]
    permissions: [
      {
        actions: ['Microsoft.Web/sites/publish/Action']
        notActions: []
        dataActions: []
        notDataActions: []
      }
    ]
  }
}
resource publishGrant 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: workflow
  name: guid(workflow.id, publisher.id, publishRole.id)
  properties: {
    principalId: publisher.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: publishRole.id
  }
}
resource pullGrant 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: registry
  name: guid(registry.id, publisher.id, '7f951dda-4ed3-4680-a7ca-43fe172d538d')
  properties: {
    principalId: publisher.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId(
      'Microsoft.Authorization/roleDefinitions',
      '7f951dda-4ed3-4680-a7ca-43fe172d538d'
    )
  }
}

var approvedRegistry = startsWith(toLower(image), '${toLower(registry.properties.loginServer)}/')
var immutableImage = contains(image, '@sha256:') && length(last(split(image, '@sha256:'))) == 64
var checkedImage = approvedRegistry && immutableImage ? image : fail('The publisher image must use an immutable digest from the approved registry.')
var settings = {
  AZURE_CLIENT_ID: publisher.properties.clientId
  FILEWIZE_WORKFLOW_NAME: workflow.name
  FILEWIZE_WORKFLOW_PRIVATE_IP: workflowPrivateIp
  FILEWIZE_WORKFLOW_PRIVATE_SUBNET: privateEndpointsSubnet.properties.addressPrefix
  FILEWIZE_WORKFLOW_PACKAGE_SHA256: workflowPackageSha256
}

resource job 'Microsoft.App/jobs@2024-03-01' = {
  name: '${namePrefix}-workflow-publish'
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${publisher.id}': {} }
  }
  properties: {
    environmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: {
      triggerType: 'Manual'
      manualTriggerConfig: { parallelism: 1, replicaCompletionCount: 1 }
      replicaTimeout: 1200
      replicaRetryLimit: 0
      registries: [{ server: registry.properties.loginServer, identity: publisher.id }]
    }
    template: {
      containers: [
        {
          name: 'publish'
          image: checkedImage
          resources: { cpu: json('0.25'), memory: '0.5Gi' }
          env: map(items(settings), pair => { name: pair.key, value: string(pair.value) })
        }
      ]
    }
  }
  dependsOn: [publishGrant, pullGrant]
}

output jobName string = job.name
output publisherPrincipalId string = publisher.properties.principalId
