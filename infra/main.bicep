targetScope = 'resourceGroup'

@description('Azure region for the Container Apps environment and Sandbox Group.')
param location string = resourceGroup().location

@description('Globally unique base name for the web app resources.')
@minLength(3)
@maxLength(20)
param appName string

@description('Container image URI for the Python web application.')
param containerImage string

@description('Name of the existing Azure Container Registry containing the application image.')
param containerRegistryName string

@description('Microsoft Entra app registration client ID used for in-app sign-in.')
param entraClientId string

@secure()
@description('Microsoft Entra app registration client secret stored as a Container App secret.')
param entraClientSecret string

@secure()
@description('Random string used to sign session cookies.')
param sessionSecret string

@description('OpenAI model used by the sandbox agent.')
param openAiModel string = 'gpt-4.1-mini'

@description('Name of the Container Apps Sandbox Group for the Worker agent.')
param sandboxGroupName string = '${appName}-sandboxes'

var acrPullRoleId = '7f951dda-4ed3-4680-a7ca-43fe172d538d'

resource containerRegistry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = {
  name: containerRegistryName
}

resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2022-10-01' = {
  name: '${appName}-logs'
  location: location
  properties: {
    retentionInDays: 30
    sku: {
      name: 'PerGB2018'
    }
  }
}

// Workspace-based Application Insights: telemetry lands in the same Log
// Analytics workspace as the container logs.
resource appInsights 'Microsoft.Insights/components@2020-02-02' = {
  name: '${appName}-insights'
  location: location
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: logAnalytics.id
  }
}

resource managedEnvironment 'Microsoft.App/managedEnvironments@2026-07-01' = {
  name: '${appName}-env'
  location: location
  properties: {
    environmentMode: 'Express'
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logAnalytics.properties.customerId
        sharedKey: logAnalytics.listKeys().primarySharedKey
      }
    }
    peerAuthentication: {
      mtls: {
        enabled: false
      }
    }
    peerTrafficConfiguration: {
      encryption: {
        enabled: false
      }
    }
    publicNetworkAccess: 'Enabled'
  }
}

resource sandboxGroup 'Microsoft.App/sandboxGroups@2026-07-01' = {
  name: sandboxGroupName
  location: location
  properties: {
    environmentId: managedEnvironment.id
  }
}

resource appIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${appName}-identity'
  location: location
}

// Like "Container Apps SandboxGroup Data Owner" but without access to
// secrets, so the web app can run sandboxes but cannot read the OpenAI key.
resource sandboxRunnerRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(resourceGroup().id, 'sandbox-runner-no-secrets')
  properties: {
    roleName: 'Sandbox Runner (no secrets) - ${resourceGroup().name}'
    description: 'Create, run, and delete sandboxes without reading Sandbox Group secrets.'
    type: 'CustomRole'
    assignableScopes: [
      resourceGroup().id
    ]
    permissions: [
      {
        actions: []
        notActions: []
        dataActions: [
          'Microsoft.App/sandboxGroups/*/read'
          'Microsoft.App/sandboxGroups/*/write'
          'Microsoft.App/sandboxGroups/*/delete'
          'Microsoft.App/sandboxGroups/*/action'
        ]
        notDataActions: [
          'Microsoft.App/sandboxGroups/secrets/*'
        ]
      }
    ]
  }
}

resource sandboxGroupAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(sandboxGroup.id, appIdentity.id, sandboxRunnerRole.id)
  scope: sandboxGroup
  properties: {
    roleDefinitionId: sandboxRunnerRole.id
    principalId: appIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource containerRegistryPullAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(containerRegistry.id, appIdentity.id, acrPullRoleId)
  scope: containerRegistry
  properties: {
    roleDefinitionId: subscriptionResourceId(
      'Microsoft.Authorization/roleDefinitions',
      acrPullRoleId
    )
    principalId: appIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource containerApp 'Microsoft.App/containerApps@2025-01-01' = {
  name: appName
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${appIdentity.id}': {}
    }
  }
  properties: {
    environmentId: managedEnvironment.id
    configuration: {
      activeRevisionsMode: 'Single'
      registries: [
        {
          server: containerRegistry.properties.loginServer
          identity: appIdentity.id
        }
      ]
      ingress: {
        external: true
        targetPort: 8000
        transport: 'http'
        allowInsecure: false
      }
      secrets: [
        {
          name: 'entra-client-secret'
          value: entraClientSecret
        }
        {
          name: 'session-secret'
          value: sessionSecret
        }
        {
          name: 'appinsights-connection-string'
          value: appInsights.properties.ConnectionString
        }
      ]
    }
    template: {
      containers: [
        {
          name: 'web'
          image: containerImage
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
          env: [
            {
              name: 'ENTRA_TENANT_ID'
              value: tenant().tenantId
            }
            {
              name: 'ENTRA_CLIENT_ID'
              value: entraClientId
            }
            {
              name: 'ENTRA_CLIENT_SECRET'
              secretRef: 'entra-client-secret'
            }
            {
              name: 'SESSION_SECRET'
              secretRef: 'session-secret'
            }
            {
              name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
              secretRef: 'appinsights-connection-string'
            }
            {
              name: 'OTEL_SERVICE_NAME'
              value: appName
            }
            {
              name: 'OPENAI_MODEL'
              value: openAiModel
            }
            {
              name: 'AZURE_SUBSCRIPTION_ID'
              value: subscription().subscriptionId
            }
            {
              name: 'AZURE_RESOURCE_GROUP'
              value: resourceGroup().name
            }
            {
              name: 'AZURE_SANDBOX_GROUP'
              value: sandboxGroup.name
            }
            {
              name: 'AZURE_REGION'
              value: location
            }
            {
              name: 'AZURE_CLIENT_ID'
              value: appIdentity.properties.clientId
            }
          ]
        }
      ]
      scale: {
        minReplicas: 1
        maxReplicas: 1
      }
    }
  }
  dependsOn: [
    sandboxGroupAccess
    containerRegistryPullAccess
  ]
}


output webAppUrl string = 'https://${containerApp.properties.configuration.ingress.fqdn}'
output sandboxGroupResourceId string = sandboxGroup.id
output appInsightsName string = appInsights.name
