targetScope = 'resourceGroup'

@description('Manual Container Apps job; run on demand by the deployment scripts (the roster schedule is off unless enabled).')
@minLength(3)
@maxLength(16)
param namePrefix string
param location string = resourceGroup().location
@description('Existing Container Apps environment to reuse.')
param environmentName string = '${namePrefix}-apps'
@allowed(['bootstrap', 'migrate', 'supervisor-init', 'roster', 'examiner-journey', 'release-grant', 'taxpayer-help', 'exam-asst'])
param jobRole string
param registryName string
@description('Immutable digest of the verified taxpayer image in the approved registry.')
param image string
param taxpayerApiClientId string
param workforceApiClientId string
param supervisorProjectId string
@description('Examiner service identity; used only by the examiner-journey job.')
param examinerIdentityName string = '${namePrefix}-examiner-id'
@description('Help consumer identity; used only by the taxpayer-help job.')
param helpIdentityName string = '${namePrefix}-help-id'
@description('Examiner Assistant consumer identity; used only by the examiner-assistant job.')
param examinerAssistantIdentityName string = '${namePrefix}-examiner-assistant-id'
@description('Enable only for the roster job after a successful manual directory and database check.')
param enableRosterSchedule bool = false
@description('UTC cron for the roster schedule; used only when enableRosterSchedule is true.')
param rosterCronExpression string = '0 */6 * * *'

resource environment 'Microsoft.App/managedEnvironments@2024-03-01' existing = {
  name: environmentName
}
resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = {
  name: registryName
}
resource databaseServer 'Microsoft.DBforPostgreSQL/flexibleServers@2024-08-01' existing = {
  name: '${namePrefix}-pg'
}
resource bootstrapIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: '${namePrefix}-db-admin-id'
}
resource portalIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: '${namePrefix}-portal-id'
}
resource exchangeIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: '${namePrefix}-exchange-id'
}
resource publisherIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: '${namePrefix}-publisher-id'
}
resource rosterIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: '${namePrefix}-roster-id'
}
resource supervisorIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: '${namePrefix}-supervisor-id'
}
resource directoryIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: '${namePrefix}-directory-id'
}
resource examinerIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: examinerIdentityName
}
resource helpIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: helpIdentityName
}
resource examinerAssistantIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: examinerAssistantIdentityName
}

var jobIdentityId = jobRole == 'roster' ? rosterIdentity.id : bootstrapIdentity.id
var jobIdentityClientId = jobRole == 'roster' ? rosterIdentity.properties.clientId : bootstrapIdentity.properties.clientId
var databaseUser = jobRole == 'roster' ? 'filewize_cloud_roster' : bootstrapIdentity.name
var identities = union(
  { '${jobIdentityId}': {} },
  jobRole == 'roster' ? { '${directoryIdentity.id}': {} } : {}
)
var commands = {
  bootstrap: [
    'python'
    '-m'
    'filewize.cloud.bootstrap'
    '--expected-server'
    databaseServer.properties.fullyQualifiedDomainName
    '--portal-principal-id'
    portalIdentity.properties.principalId
    '--exchange-principal-id'
    exchangeIdentity.properties.principalId
    '--publisher-principal-id'
    publisherIdentity.properties.principalId
    '--roster-principal-id'
    rosterIdentity.properties.principalId
    '--supervisor-principal-id'
    supervisorIdentity.properties.principalId
  ]
  // Applies only pending, checksum-verified migrations to an already-initialized database.
  migrate: [
    'python'
    '-c'
    'from filewize.config import Settings; from filewize.db import Database; Database(Settings()).migrate()'
  ]
  // Append-only SELECT/INSERT on the migration 021 tables for the portal, exchange and dispatcher.
  'release-grant': [
    'python'
    '-m'
    'filewize.cloud.bootstrap'
    '--expected-server'
    databaseServer.properties.fullyQualifiedDomainName
    '--grant-release-evidence'
  ]
  'supervisor-init': ['filewize', 'supervisor-init']
  'examiner-journey': [
    'python'
    '-m'
    'filewize.cloud.bootstrap'
    '--expected-server'
    databaseServer.properties.fullyQualifiedDomainName
    '--examiner-journey-principal-id'
    examinerIdentity.properties.principalId
  ]
  roster: ['filewize', 'sync-examiners']
  'taxpayer-help': [
    'python'
    '-m'
    'filewize.cloud.bootstrap'
    '--expected-server'
    databaseServer.properties.fullyQualifiedDomainName
    '--taxpayer-help-principal-id'
    helpIdentity.properties.principalId
  ]
  'exam-asst': [
    'python'
    '-m'
    'filewize.cloud.bootstrap'
    '--expected-server'
    databaseServer.properties.fullyQualifiedDomainName
    '--examiner-assistant-principal-id'
    examinerAssistantIdentity.properties.principalId
  ]
}
var settings = union(
  {
    AZURE_CLIENT_ID: jobIdentityClientId
    FILEWIZE_TENANT_ID: tenant().tenantId
    FILEWIZE_API_CLIENT_ID: taxpayerApiClientId
    FILEWIZE_WORKFORCE_CLIENT_ID: workforceApiClientId
    FILEWIZE_SUPERVISOR_PROJECT_ID: supervisorProjectId
    FILEWIZE_DATABASE_HOST: databaseServer.properties.fullyQualifiedDomainName
    FILEWIZE_DATABASE_NAME: 'filewize'
    FILEWIZE_DATABASE_USER: databaseUser
    FILEWIZE_DATABASE_IDENTITY_CLIENT_ID: jobIdentityClientId
  },
  jobRole == 'roster' ? {
    FILEWIZE_DIRECTORY_IDENTITY_CLIENT_ID: directoryIdentity.properties.clientId
  } : {}
)
var approvedRegistry = startsWith(toLower(image), '${toLower(registry.properties.loginServer)}/')
var immutableImage = contains(image, '@sha256:') && length(last(split(image, '@sha256:'))) == 64
var checkedImage = approvedRegistry && immutableImage ? image : fail('The job image must use an immutable digest from the approved registry.')
var triggerType = enableRosterSchedule ? (jobRole == 'roster' ? 'Schedule' : fail('Only the roster job may be scheduled.')) : 'Manual'
var triggerConfig = enableRosterSchedule ? {
  scheduleTriggerConfig: { cronExpression: rosterCronExpression, parallelism: 1, replicaCompletionCount: 1 }
} : {
  manualTriggerConfig: { parallelism: 1, replicaCompletionCount: 1 }
}

resource job 'Microsoft.App/jobs@2024-03-01' = {
  name: '${namePrefix}-${jobRole}'
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: identities
  }
  properties: {
    environmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: union(
      {
        triggerType: triggerType
        replicaTimeout: 600
        replicaRetryLimit: 0
        registries: [{ server: registry.properties.loginServer, identity: jobIdentityId }]
      },
      triggerConfig
    )
    template: {
      containers: [
        {
          name: jobRole
          image: checkedImage
          command: commands[jobRole]
          resources: { cpu: json('0.25'), memory: '0.5Gi' }
          env: map(items(settings), pair => { name: pair.key, value: string(pair.value) })
        }
      ]
    }
  }
}

output jobName string = job.name
