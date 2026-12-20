targetScope = 'resourceGroup'

@description('Optional private-network variant. Use only DNS zones returned by the deployed scheduler private-link metadata.')
param namePrefix string
param location string = resourceGroup().location
@minLength(1)
@maxLength(5)
param schedulerPrivateDnsZoneNames array

resource network 'Microsoft.Network/virtualNetworks@2024-05-01' existing = {
  name: '${namePrefix}-vnet'
}
resource endpointsSubnet 'Microsoft.Network/virtualNetworks/subnets@2024-05-01' existing = {
  parent: network
  name: 'private-endpoints'
}
resource scheduler 'Microsoft.DurableTask/schedulers@2026-02-01' existing = {
  name: '${namePrefix}-scheduler'
}

resource schedulerDns 'Microsoft.Network/privateDnsZones@2024-06-01' = [
  for zoneName in schedulerPrivateDnsZoneNames: {
    name: zoneName
    location: 'global'
  }
]
resource schedulerDnsLinks 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = [
  for (zoneName, index) in schedulerPrivateDnsZoneNames: {
    parent: schedulerDns[index]
    name: '${namePrefix}-scheduler'
    location: 'global'
    properties: {
      virtualNetwork: { id: network.id }
      registrationEnabled: false
    }
  }
]
resource schedulerEndpoint 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: '${namePrefix}-scheduler-pe'
  location: location
  properties: {
    subnet: { id: endpointsSubnet.id }
    privateLinkServiceConnections: [
      {
        name: 'scheduler'
        properties: {
          privateLinkServiceId: scheduler.id
          groupIds: ['scheduler']
        }
      }
    ]
  }
}
resource schedulerDnsGroup 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: schedulerEndpoint
  name: 'default'
  properties: {
    privateDnsZoneConfigs: [
      for (zoneName, index) in schedulerPrivateDnsZoneNames: {
        name: 'scheduler-${index}'
        properties: { privateDnsZoneId: schedulerDns[index].id }
      }
    ]
  }
  dependsOn: [schedulerDnsLinks]
}

output privateEndpointId string = schedulerEndpoint.id
