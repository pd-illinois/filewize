targetScope = 'resourceGroup'

@description('Existing Filewize storage account; account security/network settings are unchanged.')
param storageAccountName string
@description('Existing workforce managed identity.')
param examinerIdentityName string
@description('Approved local outbound bridge operator, not a Supervisor-role grant.')
param localPrincipalId string
@allowed(['User', 'ServicePrincipal'])
param localPrincipalType string

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: storageAccountName
}
resource tables 'Microsoft.Storage/storageAccounts/tableServices@2023-05-01' existing = {
  parent: storage
  name: 'default'
}
resource workbench 'Microsoft.Storage/storageAccounts/tableServices/tables@2023-05-01' = {
  parent: tables
  name: 'SupervisorWorkbench'
}
resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: examinerIdentityName
}
var tableContributor = '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3'
resource gateway 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: workbench
  name: guid(workbench.id, identity.id, tableContributor)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', tableContributor)
  }
}
resource bridge 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: workbench
  name: guid(workbench.id, localPrincipalId, tableContributor)
  properties: {
    principalId: localPrincipalId
    principalType: localPrincipalType
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', tableContributor)
  }
}

output tableId string = workbench.id
