targetScope = 'resourceGroup'

param accountName string
@description('Deployment name that hosted agents reference as AZURE_AI_MODEL_DEPLOYMENT_NAME.')
param deploymentName string = 'filewize-model'
@description('Model catalog name. Check regional availability and quota before provisioning.')
param modelName string = 'gpt-4.1'
param modelVersion string = '2025-04-14'
param skuName string = 'GlobalStandard'
param capacity int = 10

resource account 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: accountName
}

resource model 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: account
  name: deploymentName
  sku: {
    name: skuName
    capacity: capacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: modelName
      version: modelVersion
    }
    versionUpgradeOption: 'NoAutoUpgrade'
  }
}

output deploymentId string = model.id
output deploymentName string = model.name
