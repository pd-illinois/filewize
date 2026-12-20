targetScope = 'resourceGroup'

param accountName string
param location string = resourceGroup().location
param operatorPrincipalId string
@allowed(['User', 'ServicePrincipal'])
param operatorPrincipalType string = 'User'

resource documents 'Microsoft.CognitiveServices/accounts@2023-05-01' = {
  name: accountName
  location: location
  kind: 'FormRecognizer'
  sku: {
    name: 'S0'
  }
  properties: {
    customSubDomainName: accountName
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
  }
}

resource analyst 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: documents
  name: guid(documents.id, operatorPrincipalId, 'document-analysis-user')
  properties: {
    principalId: operatorPrincipalId
    principalType: operatorPrincipalType
    roleDefinitionId: subscriptionResourceId(
      'Microsoft.Authorization/roleDefinitions', 'a97b65f3-24c7-4388-baec-2e87135dc908'
    )
  }
}

output endpoint string = documents.properties.endpoint
