// Standalone, incremental, resource-group deployment. Does not configure/enable the app.
// Preflight model/version/SKU, quota, capacity, names and DNS links again before deployment.
// DNS requirements: https://learn.microsoft.com/azure/private-link/private-endpoint-dns
// Network isolation: https://learn.microsoft.com/azure/foundry/how-to/configure-private-link
// Lifecycle: https://learn.microsoft.com/azure/storage/blobs/lifecycle-management-policy-structure
targetScope = 'resourceGroup'

@description('Foundry/model region. Must support the pinned model on regional Standard with available quota/capacity.')
@minLength(1)
param aiLocation string = 'eastus2'

@description('Storage and private endpoint region; must match the existing VNet region.')
@minLength(1)
param networkLocation string = 'westus2'

@description('New AIServices account and globally unique custom subdomain. Use lowercase alphanumerics/hyphens, beginning/ending with alphanumeric.')
@minLength(2)
@maxLength(64)
param aiAccountName string = 'aif-ada-poc-33f3poc'

@description('New Foundry project; alphanumerics, hyphens, underscores or periods, beginning with alphanumeric.')
@minLength(2)
@maxLength(64)
param projectName string = 'ada-remediation'

@description('New model deployment name; alphanumerics, hyphens or underscores, beginning/ending with alphanumeric.')
@minLength(2)
@maxLength(64)
param deploymentName string = 'alt-text-v1'

@description('GA vision-capable OpenAI model. Any change requires a fresh regional Standard support/quota/capacity check.')
@minLength(1)
param modelName string = 'gpt-4.1-mini'

@description('Explicit pinned version; never leave blank. Revalidate lifecycle/retirement before deployment.')
@minLength(1)
param modelVersion string = '2025-04-14'

@description('Pilot capacity units. For the default model, 100 units = 100,000 TPM / 100 RPM. This is a rate limit, not reserved throughput or a spending cap.')
@allowed([
  10
  20
  100
])
param modelCapacity int = 100

@description('New globally unique storage account name; 3-24 lowercase letters/numbers only.')
@minLength(3)
@maxLength(24)
param storageAccountName string = 'stadaai33f3poc'

@description('Existing VNet in this resource group. Referenced only; no VNet/subnet/policy changes.')
@minLength(2)
@maxLength(64)
param vnetName string = 'vnet-ada-poc-33f3poc'

@description('Existing nondelegated private endpoint subnet, discovered read-only. Not the app integration subnet.')
@minLength(1)
@maxLength(80)
param privateEndpointSubnetName string = 'snet-private-endpoints'

@description('Existing app system-assigned managed identity object/principal ID; no operator data-plane assignments.')
@minLength(36)
@maxLength(36)
param appPrincipalId string = '99440b29-7a17-43f6-aaa6-e4a36ef98eb4'

@description('Tags on new taggable resources only.')
param tags object = {
  environment: 'pilot'
  workload: 'pdf-ada-remediation'
  component: 'llm'
}

var containerName = 'llm-data'
// These zones are NEW in the pilot RG. Never substitute an existing zone without a new preflight.
// The identically named Blob zone in another RG is not linked to this VNet and is not modified.
var aiDnsZoneNames = [
  'privatelink.openai.azure.com'
  'privatelink.cognitiveservices.azure.com'
  'privatelink.services.ai.azure.com'
]
var privateDnsZoneNames = concat(aiDnsZoneNames, [
  'privatelink.blob.${environment().suffixes.storage}'
])
var openAiUserRoleId = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
)
var blobContributorRoleId = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
)

resource vnet 'Microsoft.Network/virtualNetworks@2024-07-01' existing = {
  name: vnetName
}

resource privateEndpointSubnet 'Microsoft.Network/virtualNetworks/subnets@2024-07-01' existing = {
  parent: vnet
  name: privateEndpointSubnetName
}

resource aiAccount 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: aiAccountName
  location: aiLocation
  kind: 'AIServices'
  sku: {
    name: 'S0'
  }
  identity: {
    type: 'SystemAssigned'
  }
  tags: tags
  properties: {
    allowProjectManagement: true
    customSubDomainName: aiAccountName
    disableLocalAuth: true
    dynamicThrottlingEnabled: false
    publicNetworkAccess: 'Disabled'
    restrictOutboundNetworkAccess: true
    networkAcls: {
      defaultAction: 'Deny'
      ipRules: []
      virtualNetworkRules: []
    }
  }
}

// Native resource identities only; neither identity receives access to application data.
// No agents, capability host, project connections, Search, Cosmos, OCR or agent VNet injection.
resource project 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' = {
  parent: aiAccount
  name: projectName
  location: aiLocation
  identity: {
    type: 'SystemAssigned'
  }
  tags: tags
  properties: {
    displayName: projectName
    description: 'Pilot PDF accessibility alt-text model project; no Agent Service.'
  }
}

resource modelDeployment 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: aiAccount
  name: deploymentName
  sku: {
    // Deliberately not configurable: never fall back to GlobalStandard/DataZoneStandard.
    name: 'Standard'
    capacity: modelCapacity
  }
  tags: tags
  properties: {
    model: {
      format: 'OpenAI'
      name: modelName
      version: modelVersion
    }
    versionUpgradeOption: 'NoAutoUpgrade'
    // Omit raiPolicyName to retain the service's default content filters.
    // Dynamic quota is disabled on the account; no spillover deployment is configured.
  }
}

resource storage 'Microsoft.Storage/storageAccounts@2025-01-01' = {
  name: storageAccountName
  location: networkLocation
  kind: 'StorageV2'
  sku: {
    name: 'Standard_LRS'
  }
  tags: tags
  properties: {
    accessTier: 'Hot'
    supportsHttpsTrafficOnly: true
    minimumTlsVersion: 'TLS1_2'
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    allowBlobPublicAccess: false
    allowCrossTenantReplication: false
    publicNetworkAccess: 'Disabled'
    networkAcls: {
      defaultAction: 'Deny'
      bypass: 'None'
      ipRules: []
      virtualNetworkRules: []
    }
    encryption: {
      keySource: 'Microsoft.Storage'
      services: {
        blob: {
          enabled: true
          keyType: 'Account'
        }
      }
    }
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2025-01-01' = {
  parent: storage
  name: 'default'
  properties: {
    // Ephemeral derived JSON only; do not extend retention through versions/soft delete.
    isVersioningEnabled: false
    deleteRetentionPolicy: {
      enabled: false
    }
    containerDeleteRetentionPolicy: {
      enabled: false
    }
  }
}

resource container 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' = {
  parent: blobService
  name: containerName
  properties: {
    publicAccess: 'None'
    metadata: {
      purpose: 'derived-json-only'
    }
  }
}

// Application code must enforce JSON-only writes and TTL on reads. IaC cannot inspect payloads.
// Never persist uploaded PDFs/images here. Lifecycle deletion is asynchronous, not an exact TTL.
resource lifecycle 'Microsoft.Storage/storageAccounts/managementPolicies@2025-01-01' = {
  parent: storage
  name: 'default'
  properties: {
    policy: {
      rules: [
        for prefix in [
          'cache'
          'provenance'
          'budgets'
        ]: {
          name: 'Delete${prefix}After7Days'
          enabled: true
          type: 'Lifecycle'
          definition: {
            filters: {
              blobTypes: [
                'blockBlob'
              ]
              prefixMatch: [
                '${containerName}/${prefix}/'
              ]
            }
            actions: {
              baseBlob: {
                delete: {
                  daysAfterModificationGreaterThan: 7
                }
              }
              snapshot: {
                delete: {
                  daysAfterCreationGreaterThan: 7
                }
              }
              version: {
                delete: {
                  daysAfterCreationGreaterThan: 7
                }
              }
            }
          }
        }
      ]
    }
  }
}

resource appInference 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: aiAccount
  name: guid(aiAccount.id, appPrincipalId, openAiUserRoleId)
  properties: {
    roleDefinitionId: openAiUserRoleId
    principalId: appPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource appBlobCrud 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: container
  name: guid(container.id, appPrincipalId, blobContributorRoleId)
  properties: {
    roleDefinitionId: blobContributorRoleId
    principalId: appPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource privateDnsZones 'Microsoft.Network/privateDnsZones@2024-06-01' = [
  for zoneName in privateDnsZoneNames: {
    name: zoneName
    location: 'global'
    tags: tags
  }
]

resource dnsVnetLinks 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = [
  for (zoneName, i) in privateDnsZoneNames: {
    parent: privateDnsZones[i]
    name: '${vnetName}-llm'
    location: 'global'
    tags: tags
    properties: {
      registrationEnabled: false
      virtualNetwork: {
        id: vnet.id
      }
    }
  }
]

resource aiPrivateEndpoint 'Microsoft.Network/privateEndpoints@2024-07-01' = {
  name: 'pe-${aiAccountName}'
  location: networkLocation
  tags: tags
  properties: {
    subnet: {
      id: privateEndpointSubnet.id
    }
    privateLinkServiceConnections: [
      {
        name: 'foundry-account'
        properties: {
          privateLinkServiceId: aiAccount.id
          groupIds: [
            'account'
          ]
        }
      }
    ]
  }
}

resource aiDnsZoneGroup 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-07-01' = {
  parent: aiPrivateEndpoint
  name: 'default'
  properties: {
    privateDnsZoneConfigs: [
      for (zoneName, i) in aiDnsZoneNames: {
        name: zoneName
        properties: {
          privateDnsZoneId: privateDnsZones[i].id
        }
      }
    ]
  }
}

resource blobPrivateEndpoint 'Microsoft.Network/privateEndpoints@2024-07-01' = {
  name: 'pe-${storageAccountName}-blob'
  location: networkLocation
  tags: tags
  properties: {
    subnet: {
      id: privateEndpointSubnet.id
    }
    privateLinkServiceConnections: [
      {
        name: 'blob'
        properties: {
          privateLinkServiceId: storage.id
          groupIds: [
            'blob'
          ]
        }
      }
    ]
  }
}

resource blobDnsZoneGroup 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-07-01' = {
  parent: blobPrivateEndpoint
  name: 'default'
  properties: {
    privateDnsZoneConfigs: [
      {
        name: 'blob'
        properties: {
          privateDnsZoneId: privateDnsZones[3].id
        }
      }
    ]
  }
}

@description('OpenAI service base URL, not a project URL or a deployment-specific route. Entra ID authentication only.')
output ADA_LLM_ENDPOINT string = 'https://${aiAccountName}.openai.azure.com/'

output ADA_LLM_DEPLOYMENT string = modelDeployment.name
output ADA_LLM_MODEL_VERSION string = modelVersion

@description('Blob service base URL; use the llm-data container with Entra ID. Not a SAS URL or connection string.')
output ADA_LLM_STORAGE_URL string = storage.properties.primaryEndpoints.blob
// ADA_LLM_ENABLED is intentionally not set. Enable in the parent only after code/connectivity tests.
