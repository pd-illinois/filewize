targetScope = 'resourceGroup'

// Optional and OFF by default. Only for tenants whose governance policy denies
// public network access on Storage and where a documented waiver is approved.
// Deploy it by setting `enablePolicyExemptions=true` in the azd environment.

param storageAccountName string

@description('Resource ID of the policy assignment to exempt, for example a management-group assignment owned by your platform team.')
param policyAssignmentId string

@description('Policy definition reference IDs inside the assignment that the waiver covers.')
param policyDefinitionReferenceIds array = [
  'StorageAccountPublicNetworkModify'
]

param exemptionName string
param displayName string = 'Filewize sample storage public access'

@description('Fixed UTC expiry; keep it short and review before it lapses.')
param expiresOn string = dateTimeAdd(utcNow(), 'P90D')

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: storageAccountName
}

resource exemption 'Microsoft.Authorization/policyExemptions@2022-07-01-preview' = {
  scope: storage
  name: exemptionName
  properties: {
    displayName: displayName
    description: 'Authenticated access only (shared keys and anonymous blob access remain disabled); synthetic sample data only.'
    policyAssignmentId: policyAssignmentId
    policyDefinitionReferenceIds: policyDefinitionReferenceIds
    exemptionCategory: 'Waiver'
    assignmentScopeValidation: 'Default'
    expiresOn: expiresOn
    metadata: {
      project: 'filewize-v2'
      rollback: 'Disable Storage public network access and read back; expiry does not close the endpoint automatically.'
    }
  }
}

output exemptionId string = exemption.id
