targetScope = 'resourceGroup'

@description('Custom role that lets a hosted-agent identity create model Responses and nothing else.')
param roleName string

resource responsesInvoker 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(resourceGroup().id, 'filewize-responses-invoker', roleName)
  properties: {
    roleName: roleName
    description: 'Create model Responses in the Filewize Foundry account; code enforces store=false. No agent management, response reads or deletion.'
    type: 'CustomRole'
    permissions: [
      {
        actions: []
        notActions: []
        dataActions: [
          'Microsoft.CognitiveServices/accounts/OpenAI/responses/write'
          'Microsoft.CognitiveServices/accounts/AIServices/responses/write'
        ]
        notDataActions: []
      }
    ]
    assignableScopes: [resourceGroup().id]
  }
}

output roleDefinitionId string = responsesInvoker.id
