targetScope = 'subscription'

// Subscription-scope entry point for `azd provision`. It creates the resource group and
// chains the modules in this folder in dependency order. Every stage is idempotent: re-run
// `azd provision` as image digests, Entra app ids and hosted-agent identities become known.
// See README.md ("Deploy to Azure") for the staged flow.

@description('azd environment name. Used for the resource group name and to derive unique resource names.')
@minLength(1)
@maxLength(30)
param environmentName string

@description('Primary Azure region for every resource except where noted.')
param location string

@description('Region for the Foundry account and model deployment. Empty uses the primary region. Pick a region with quota for the chosen model.')
param foundryLocation string = ''

@description('Short lowercase prefix (3-6 characters) for resource names.')
@minLength(3)
@maxLength(6)
param prefix string = 'fwv2'

param tenantId string = tenant().tenantId

@description('Object id of the person or service principal that administers the deployment (azd sets AZURE_PRINCIPAL_ID).')
param principalId string
@allowed(['User', 'ServicePrincipal'])
param principalType string = 'User'

// ---- Entra application registrations (created by scripts/deploy/entra-apps.ps1) ----
@description('Client id of the taxpayer API app registration.')
param taxpayerApiClientId string = ''
@description('Client id of the examiner (workforce) API app registration.')
param workforceApiClientId string = ''
@description('Client id of the examiner (workforce) SPA app registration.')
param workforceSpaClientId string = ''
@description('Optional supervisor project id shared by the Workbench and the supervisor workers.')
param supervisorProjectId string = ''

// ---- Networking and governance switches ----
@description('Storage and Function host storage public network access. Shared-key access is always disabled.')
@allowed(['Enabled', 'Disabled'])
param storagePublicNetworkAccess string = 'Enabled'
@description('Allow Azure-hosted services (Container Apps) through the PostgreSQL firewall.')
param postgresAllowAzureServices bool = true
// azd substitutes environment variables as strings, so list, object, number and boolean
// settings are passed as text and converted below.
@description('Extra client IP addresses allowed to reach PostgreSQL, as a JSON array string, for example ["203.0.113.4"].')
param postgresClientIpAddressesJson string = '[]'
@description('OFF by default ("true" to enable). Creates policy exemptions for the two storage accounts when your tenant policy denies public network access.')
param enablePolicyExemptions string = 'false'
@description('Policy assignment resource id to exempt. Required when enablePolicyExemptions is true.')
param policyAssignmentId string = ''
param policyDefinitionReferenceIds array = ['StorageAccountPublicNetworkModify']

// ---- Container images. Empty keeps each app on a stopped placeholder (stage 1). ----
@description('Digest-pinned image from the deployed registry for the taxpayer portal (services/taxpayer).')
param portalImage string = ''
@description('Digest-pinned image from the deployed registry for workers, jobs, dispatcher and consumers (services/dispatcher).')
param backendImage string = ''
@description('Image for the examiner Workbench (services/examiner). Tag or digest.')
param examinerImage string = ''

// ---- Foundry and hosted agents ----
@description('Model catalog name to deploy. Verify regional availability and quota first.')
param modelName string = 'gpt-4.1'
param modelVersion string = '2025-04-14'
param modelSkuName string = 'GlobalStandard'
param modelCapacity string = '10'
param modelDeploymentName string = 'filewize-model'
param foundryProjectName string = 'filewize-tax-defense'
@description('Hosted-agent workload identities as a JSON object string: {"FraudScoring":"<guid>","Verification":"<guid>","TaxpayerHelp":"<guid>","ExaminerAssistant":"<guid>"}. Known only after the agents are deployed.')
param agentWorkloadsJson string = '{}'
@description('Hosted-agent names keyed by role. Defaults match agents/azure.yaml.')
param agentNames object = {
  FraudScoring: 'filewize-fraud-scoring'
  Verification: 'filewize-verification'
  TaxpayerHelp: 'filewize-taxpayer-help'
  ExaminerAssistant: 'filewize-examiner-assistant'
}
param operationsOwnerObjectId string = ''
@description('Optional webhook that receives dispatch receipts.')
param receiptWebhookUrl string = ''

// ---- Optional MCP tool servers (advanced; need scoring endpoints from the ML workspace) ----
param fraudScoringEndpointUrl string = ''
param documentTamperingEndpointUrl string = ''
param mcpAudience string = ''
param mcpCallerObjectIdsJson string = '[]'

@description('JSON object string mapping Entra object id to display name for the examiner Claim Journey tab (synthetic personas only).')
param journeyPersonasJson string = '{}'
@description('"true" deploys the optional Azure Machine Learning workspace used for public-data EDA and the fraud / tampering models.')
param deployMachineLearning string = 'false'

var agentWorkloads = json(empty(agentWorkloadsJson) ? '{}' : agentWorkloadsJson)
var mcpCallerObjectIds = json(empty(mcpCallerObjectIdsJson) ? '[]' : mcpCallerObjectIdsJson)
var journeyPersonas = json(empty(journeyPersonasJson) ? '{}' : journeyPersonasJson)
var postgresClientIpAddresses = json(empty(postgresClientIpAddressesJson) ? '[]' : postgresClientIpAddressesJson)
var policyExemptionsEnabled = enablePolicyExemptions == 'true'
var mlEnabled = deployMachineLearning == 'true'
var effectiveFoundryLocation = empty(foundryLocation) ? location : foundryLocation

var suffix = uniqueString(subscription().id, environmentName)
var namePrefix = '${prefix}-${take(suffix, 8)}'
var placeholderImage = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'
var runtimeEnabled = !empty(backendImage)
var dataStorageName = '${prefix}data${suffix}'
var hostStorageName = '${prefix}wf${suffix}'
var registryName = '${prefix}acr${suffix}'
var foundryAccountName = '${namePrefix}-foundry'
var documentAccountName = '${namePrefix}-docint'
var tags = {
  'azd-env-name': environmentName
  project: 'filewize-v2'
  'data-classification': 'synthetic-only'
}

resource rg 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: 'rg-${environmentName}'
  location: location
  tags: tags
}

module protectedStorage './storage-parents.bicep' = {
  scope: rg
  name: 'protected-storage'
  params: {
    storageAccountName: dataStorageName
    location: location
    publicNetworkAccess: storagePublicNetworkAccess
  }
}

module core './core.bicep' = {
  scope: rg
  name: 'core'
  params: {
    namePrefix: namePrefix
    location: location
    protectedStorageAccountName: protectedStorage.outputs.accountName
    registryName: registryName
    localPrincipalId: principalId
    localPrincipalType: principalType
    tenantId: tenantId
  }
}

module documentIntelligence './document-intelligence.bicep' = {
  scope: rg
  name: 'document-intelligence'
  params: {
    accountName: documentAccountName
    location: location
    operatorPrincipalId: principalId
    operatorPrincipalType: principalType
  }
}

module workflowStorage './taxpayer-public-workflow-storage.bicep' = {
  scope: rg
  name: 'workflow-storage'
  params: {
    namePrefix: namePrefix
    location: location
    storageAccountName: hostStorageName
    enablePublicAccess: storagePublicNetworkAccess == 'Enabled'
  }
  dependsOn: [core]
}

module isolation './taxpayer-isolation.bicep' = {
  scope: rg
  name: 'isolation'
  params: {
    namePrefix: namePrefix
    location: location
    storageAccountName: protectedStorage.outputs.accountName
    serviceBusNamespaceName: core.outputs.serviceBusName
    registryName: core.outputs.registryName
    documentAccountName: documentAccountName
    examinerIdentityName: core.outputs.examinerIdentityName
  }
  dependsOn: [documentIntelligence]
}

module database './taxpayer-public-foundation.bicep' = {
  scope: rg
  name: 'database'
  params: {
    namePrefix: namePrefix
    location: location
    bootstrapPrincipalId: isolation.outputs.identities.bootstrap.principalId
    allowAzureServices: postgresAllowAzureServices
    outboundIpAddresses: postgresClientIpAddresses
  }
}

module workflow './taxpayer-public-workflow.bicep' = {
  scope: rg
  name: 'workflow'
  params: {
    namePrefix: namePrefix
    location: location
    workflowAppName: '${namePrefix}-workflow'
    hostStorageAccountName: workflowStorage.outputs.storageAccountName
    protectedStorageAccountName: protectedStorage.outputs.accountName
    serviceBusNamespaceName: core.outputs.serviceBusName
    applicationInsightsName: core.outputs.applicationInsightsName
    enableWorkflow: true
  }
  dependsOn: [isolation]
}

module supervisorWorkspace './supervisor-workspace.bicep' = {
  scope: rg
  name: 'supervisor-workspace'
  params: {
    storageAccountName: protectedStorage.outputs.accountName
    examinerIdentityName: core.outputs.examinerIdentityName
    localPrincipalId: principalId
    localPrincipalType: principalType
  }
}

module examinerNotifications './examiner-notifications.bicep' = {
  scope: rg
  name: 'examiner-notifications'
  params: {
    storageAccountName: protectedStorage.outputs.accountName
    serviceBusNamespaceName: core.outputs.serviceBusName
    examinerIdentityName: core.outputs.examinerIdentityName
    localPrincipalId: principalId
    localPrincipalType: principalType
  }
}

module policyExemptions './policy-exemption.bicep' = [
  for (name, i) in [dataStorageName, hostStorageName]: if (policyExemptionsEnabled) {
    scope: rg
    name: 'policy-exemption-${i}'
    params: {
      storageAccountName: name
      policyAssignmentId: policyAssignmentId
      policyDefinitionReferenceIds: policyDefinitionReferenceIds
      exemptionName: 'filewize-public-access-${take(suffix, 6)}-${i}'
    }
    dependsOn: [protectedStorage, workflowStorage]
  }
]

// ---- Foundry account, project, model and agent authorities ----
module foundry './foundry.bicep' = {
  scope: rg
  name: 'foundry'
  params: {
    location: effectiveFoundryLocation
    accountName: foundryAccountName
    projectName: foundryProjectName
    serviceBusName: core.outputs.serviceBusName
    operatorPrincipalId: principalId
    operatorPrincipalType: principalType
  }
}

module foundryModel './foundry-model.bicep' = {
  scope: rg
  name: 'foundry-model'
  params: {
    accountName: foundryAccountName
    deploymentName: modelDeploymentName
    modelName: modelName
    modelVersion: modelVersion
    skuName: modelSkuName
    capacity: int(modelCapacity)
  }
  dependsOn: [foundry]
}

module responsesInvokerRole './foundry-responses-invoker-role.bicep' = {
  scope: rg
  name: 'responses-invoker-role'
  params: {
    roleName: 'Filewize Responses Invoker (${environmentName})'
  }
}

var fraudAgentId = agentWorkloads.?FraudScoring ?? ''
var verificationAgentId = agentWorkloads.?Verification ?? ''
var helpAgentId = agentWorkloads.?TaxpayerHelp ?? ''
var assistantAgentId = agentWorkloads.?ExaminerAssistant ?? ''

module fraudAuthority './foundry-hired-authority.bicep' = if (!empty(fraudAgentId)) {
  scope: rg
  name: 'fraud-authority'
  params: {
    namespaceName: core.outputs.serviceBusName
    foundryAccountName: foundryAccountName
    hiredPrincipalId: fraudAgentId
    operatorPrincipalId: principalId
    operatorPrincipalType: principalType
    responsesRoleDefinitionId: responsesInvokerRole.outputs.roleDefinitionId
  }
  dependsOn: [foundry]
}

module verificationAuthority './verification-authority.bicep' = if (!empty(verificationAgentId)) {
  scope: rg
  name: 'verification-authority'
  params: {
    namespaceName: core.outputs.serviceBusName
    hiredPrincipalId: verificationAgentId
  }
}

// ---- Container apps. Each one stays on a stopped placeholder until its image is supplied. ----
module portal './taxpayer-portal.bicep' = {
  scope: rg
  name: 'portal'
  params: {
    namePrefix: namePrefix
    location: location
    environmentName: core.outputs.environmentName
    registryName: core.outputs.registryName
    protectedStorageAccountName: protectedStorage.outputs.accountName
    serviceBusNamespaceName: core.outputs.serviceBusName
    documentAccountName: documentAccountName
    taxpayerApiClientId: taxpayerApiClientId
    supervisorProjectId: supervisorProjectId
    image: empty(portalImage) ? placeholderImage : portalImage
    configureRegistry: !empty(portalImage)
    enableIngress: !empty(portalImage)
  }
  dependsOn: [isolation, database]
}

var workerRoles = ['exchange', 'publisher', 'supervisor']
module workers './taxpayer-worker.bicep' = [
  for role in workerRoles: {
    scope: rg
    name: 'worker-${role}'
    params: {
      namePrefix: namePrefix
      location: location
      environmentName: core.outputs.environmentName
      workerRole: role
      registryName: core.outputs.registryName
      protectedStorageAccountName: protectedStorage.outputs.accountName
      serviceBusNamespaceName: core.outputs.serviceBusName
      taxpayerApiClientId: taxpayerApiClientId
      workforceApiClientId: workforceApiClientId
      supervisorProjectId: supervisorProjectId
      image: runtimeEnabled ? backendImage : placeholderImage
      configureRegistry: runtimeEnabled
      runWorker: runtimeEnabled
    }
    dependsOn: [isolation, database]
  }
]

module dispatcher './taxpayer-dispatcher.bicep' = {
  scope: rg
  name: 'dispatcher'
  params: {
    namePrefix: namePrefix
    location: location
    environmentName: core.outputs.environmentName
    registryName: core.outputs.registryName
    serviceBusNamespaceName: core.outputs.serviceBusName
    foundryAccountName: foundryAccountName
    foundryProjectName: foundryProjectName
    foundryProjectEndpoint: 'https://${foundryAccountName}.services.ai.azure.com/api/projects/${foundryProjectName}'
    agentWorkloads: agentWorkloads
    agentNames: agentNames
    operationsOwnerObjectId: operationsOwnerObjectId
    image: runtimeEnabled ? backendImage : placeholderImage
    configureRegistry: runtimeEnabled
    runWorker: runtimeEnabled && !empty(agentWorkloads)
    receiptWebhookUrl: receiptWebhookUrl
  }
  dependsOn: [isolation, database, foundry]
}

module examiner './examiner.bicep' = if (!empty(examinerImage)) {
  scope: rg
  name: 'examiner-app'
  params: {
    name: '${namePrefix}-examiner'
    location: location
    environmentName: core.outputs.environmentName
    identityName: core.outputs.examinerIdentityName
    registryName: core.outputs.registryName
    image: examinerImage
    exchangeSettings: core.outputs.exchangeSettings
    workforceApiClientId: workforceApiClientId
    workforceSpaClientId: workforceSpaClientId
    databaseHost: database.outputs.postgresHost
    journeyPersonas: journeyPersonas
  }
}

var workbenchOrigin = 'https://${namePrefix}-examiner.${core.outputs.environmentDomain}'

module helpConsumer './taxpayer-help-consumer.bicep' = if (!empty(helpAgentId)) {
  scope: rg
  name: 'help-consumer'
  params: {
    namePrefix: namePrefix
    location: location
    environmentName: core.outputs.environmentName
    registryName: core.outputs.registryName
    serviceBusNamespaceName: core.outputs.serviceBusName
    helpWorkloadId: helpAgentId
    image: runtimeEnabled ? backendImage : placeholderImage
    configureRegistry: runtimeEnabled
    runConsumer: runtimeEnabled
  }
  dependsOn: [database, helpAuthority]
}

module assistantConsumer './examiner-assistant-consumer.bicep' = if (!empty(assistantAgentId)) {
  scope: rg
  name: 'assistant-consumer'
  params: {
    namePrefix: namePrefix
    location: location
    environmentName: core.outputs.environmentName
    registryName: core.outputs.registryName
    serviceBusNamespaceName: core.outputs.serviceBusName
    assistantWorkloadId: assistantAgentId
    workbenchOrigin: workbenchOrigin
    image: runtimeEnabled ? backendImage : placeholderImage
    configureRegistry: runtimeEnabled
    runConsumer: runtimeEnabled
  }
  dependsOn: [database, assistantAuthority]
}

// The queues are created even before the agents exist; the agent and backend grants attach later.
module helpAuthority './taxpayer-help-authority.bicep' = {
  scope: rg
  name: 'help-authority'
  params: {
    namespaceName: core.outputs.serviceBusName
    hiredPrincipalId: helpAgentId
  }
}

module assistantAuthority './examiner-assistant-authority.bicep' = {
  scope: rg
  name: 'assistant-authority'
  params: {
    namespaceName: core.outputs.serviceBusName
    hiredPrincipalId: assistantAgentId
  }
}

// Optional MCP tool servers for the Fraud and Verification agents.
module fraudMcp './fraud-mcp.bicep' = if (runtimeEnabled && !empty(fraudScoringEndpointUrl) && !empty(mcpAudience) && !empty(agentWorkloads)) {
  scope: rg
  name: 'fraud-mcp'
  params: {
    namePrefix: namePrefix
    location: location
    environmentName: core.outputs.environmentName
    registryName: core.outputs.registryName
    image: backendImage
    audience: mcpAudience
    callerObjectIds: mcpCallerObjectIds
    agentWorkloads: agentWorkloads
    operationsOwnerObjectId: empty(operationsOwnerObjectId) ? principalId : operationsOwnerObjectId
    fraudScoringEndpointUrl: fraudScoringEndpointUrl
  }
  dependsOn: [database, isolation]
}

module verificationMcp './verification-mcp.bicep' = if (runtimeEnabled && !empty(documentTamperingEndpointUrl) && !empty(mcpAudience) && !empty(agentWorkloads)) {
  scope: rg
  name: 'verification-mcp'
  params: {
    namePrefix: namePrefix
    location: location
    environmentName: core.outputs.environmentName
    registryName: core.outputs.registryName
    image: backendImage
    audience: mcpAudience
    callerObjectIds: mcpCallerObjectIds
    agentWorkloads: agentWorkloads
    operationsOwnerObjectId: empty(operationsOwnerObjectId) ? principalId : operationsOwnerObjectId
    documentTamperingEndpointUrl: documentTamperingEndpointUrl
    blobAccountUrl: 'https://${dataStorageName}.blob.${environment().suffixes.storage}'
    protectedContainerPrefix: isolation.outputs.protectedContainerPrefix
    quarantineContainer: isolation.outputs.quarantineContainer
  }
  dependsOn: [database]
}

// ---- Manual maintenance jobs: database role grants, migrations and bootstrap ----
var jobRoles = runtimeEnabled
  ? union(
      ['bootstrap', 'migrate', 'release-grant', 'supervisor-init', 'roster', 'examiner-journey'],
      !empty(helpAgentId) ? ['taxpayer-help'] : [],
      !empty(assistantAgentId) ? ['exam-asst'] : []
    )
  : []
module jobs './taxpayer-maintenance-job.bicep' = [
  for role in jobRoles: {
    scope: rg
    name: 'job-${role}'
    params: {
      namePrefix: namePrefix
      location: location
      environmentName: core.outputs.environmentName
      jobRole: role
      registryName: core.outputs.registryName
      image: backendImage
      taxpayerApiClientId: taxpayerApiClientId
      workforceApiClientId: workforceApiClientId
      supervisorProjectId: supervisorProjectId
      examinerIdentityName: core.outputs.examinerIdentityName
    }
    dependsOn: [database, isolation, helpConsumer, assistantConsumer]
  }
]

// ---- Optional Azure Machine Learning workspace ----
module mlFoundation './ml-foundation.bicep' = if (mlEnabled) {
  scope: rg
  name: 'ml-foundation'
  params: {
    mlPrefix: namePrefix
    location: location
    operatorPrincipalId: principalId
    operatorPrincipalType: principalType
  }
}

module mlIdentity './ml-workspace-identity.bicep' = if (mlEnabled) {
  scope: rg
  name: 'ml-workspace-identity'
  params: {
    mlPrefix: namePrefix
    location: location
  }
  dependsOn: [mlFoundation]
}

module mlProfileCompute './ml-profile-compute.bicep' = if (mlEnabled) {
  scope: rg
  name: 'ml-profile-compute'
  params: {
    mlPrefix: namePrefix
    location: location
    operatorPrincipalId: principalId
    operatorPrincipalType: principalType
  }
  dependsOn: [mlIdentity]
}

module mlIdnetCompute './ml-idnet-compute.bicep' = if (mlEnabled) {
  scope: rg
  name: 'ml-idnet-compute'
  params: {
    mlPrefix: namePrefix
    location: location
  }
  dependsOn: [mlProfileCompute]
}

// ---- Outputs become azd environment values ----
output AZURE_LOCATION string = location
output AZURE_TENANT_ID string = tenantId
output AZURE_RESOURCE_GROUP string = rg.name
output AZURE_CONTAINER_REGISTRY_NAME string = core.outputs.registryName
output AZURE_CONTAINER_REGISTRY_ENDPOINT string = core.outputs.registryServer
output FILEWIZE_NAME_PREFIX string = namePrefix
output FILEWIZE_SERVICEBUS_NAMESPACE string = '${core.outputs.serviceBusName}.servicebus.windows.net'
output FILEWIZE_STORAGE_ACCOUNT string = protectedStorage.outputs.accountName
output FILEWIZE_POSTGRES_HOST string = database.outputs.postgresHost
output FILEWIZE_POSTGRES_DATABASE string = database.outputs.databaseName
output FILEWIZE_DOCUMENT_ACCOUNT string = documentAccountName
output FILEWIZE_WORKFLOW_APP string = workflow.outputs.workflowName
output FILEWIZE_CONTAINER_ENV string = core.outputs.environmentName
output FILEWIZE_PORTAL_ORIGIN string = portal.outputs.intendedPortalOrigin
output FILEWIZE_EXAMINER_URL string = workbenchOrigin
output FILEWIZE_FOUNDRY_ACCOUNT string = foundryAccountName
output FILEWIZE_FOUNDRY_PROJECT string = foundryProjectName
output AZURE_AI_PROJECT_ENDPOINT string = 'https://${foundryAccountName}.services.ai.azure.com/api/projects/${foundryProjectName}'
output AZURE_AI_MODEL_DEPLOYMENT_NAME string = foundryModel.outputs.deploymentName
output FILEWIZE_BOOTSTRAP_IDENTITY string = '${namePrefix}-db-admin-id'
output FILEWIZE_NOTIFICATION_QUEUE string = examinerNotifications.outputs.queueName
output FILEWIZE_EXAMINER_IDENTITY_CLIENT_ID string = isolation.outputs.identities.bootstrap.clientId
