// ============================================================
// Agentic DevOps Copilot - Azure Infrastructure (Bicep)
// Scope: Resource Group
// Deploys: Azure OpenAI, Log Analytics, App Insights, Storage, Key Vault,
//          and optional Azure Container App hosting the FastAPI server.
// ============================================================

targetScope = 'resourceGroup'

@description('Location for all resources')
param location string = resourceGroup().location

@description('Deployment environment name')
@allowed([
  'dev'
  'staging'
  'prod'
])
param environmentName string = 'dev'

@description('Project name prefix')
param projectName string = 'agentic-devops'

@description('Azure OpenAI model deployment name')
param openAIModelName string = 'gpt-4o'

@description('Azure OpenAI model version')
param openAIModelVersion string = '2024-08-06'

@description('Set true to also deploy Azure Container Apps Environment and API app')
param deployContainerApp bool = false

@description('Container image URI when deployContainerApp is true')
param containerImage string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'

var uniqueSuffix = uniqueString(resourceGroup().id, environmentName)
var openAIName = '${projectName}-${environmentName}-oai-${take(uniqueSuffix, 8)}'
var workspaceName = '${projectName}-${environmentName}-logs-${take(uniqueSuffix, 8)}'
var appInsightsName = '${projectName}-${environmentName}-insights-${take(uniqueSuffix, 8)}'
var storageAccountName = replace('${projectName}${environmentName}sa${uniqueSuffix}', '-', '')
var keyVaultName = '${projectName}-${environmentName}-kv-${take(uniqueSuffix, 6)}'
var containerEnvName = '${projectName}-${environmentName}-cae-${take(uniqueSuffix, 6)}'
var containerAppName = '${projectName}-${environmentName}-api'

// ============================================================
// Log Analytics Workspace
// ============================================================
resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2022-10-01' = {
  name: workspaceName
  location: location
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
  }
}

// ============================================================
// Application Insights
// ============================================================
resource appInsights 'Microsoft.Insights/components@2020-02-02' = {
  name: appInsightsName
  location: location
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: logAnalytics.id
  }
}

// ============================================================
// Azure OpenAI Service
// ============================================================
resource openAI 'Microsoft.CognitiveServices/accounts@2024-04-01-preview' = {
  name: openAIName
  location: location
  kind: 'OpenAI'
  sku: { name: 'S0' }
  properties: {
    customSubDomainName: openAIName
    publicNetworkAccess: 'Enabled'
  }
}

// GPT-4o deployment
resource gpt4oDeployment 'Microsoft.CognitiveServices/accounts/deployments@2024-04-01-preview' = {
  parent: openAI
  name: openAIModelName
  sku: { name: 'GlobalStandard', capacity: 10 }
  properties: {
    model: {
      format: 'OpenAI'
      name: openAIModelName
      version: openAIModelVersion
    }
  }
}

// ============================================================
// Storage Account (for shared agent storage)
// ============================================================
resource storageAccount 'Microsoft.Storage/storageAccounts@2023-01-01' = {
  name: take(storageAccountName, 24)
  location: location
  kind: 'StorageV2'
  sku: { name: 'Standard_LRS' }
  properties: {
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
  }
}

// ============================================================
// Key Vault (for secrets)
// ============================================================
resource keyVault 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: keyVaultName
  location: location
  properties: {
    sku: { family: 'A', name: 'standard' }
    tenantId: subscription().tenantId
    enableRbacAuthorization: true
    softDeleteRetentionInDays: 7
  }
}

// ============================================================
// Optional Azure Container Apps Environment + API Server
// ============================================================
resource containerEnv 'Microsoft.App/managedEnvironments@2024-03-01' = if (deployContainerApp) {
  name: containerEnvName
  location: location
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logAnalytics.properties.customerId
        sharedKey: logAnalytics.listKeys().primarySharedKey
      }
    }
  }
}

resource containerApp 'Microsoft.App/containerApps@2024-03-01' = if (deployContainerApp) {
  name: containerAppName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    managedEnvironmentId: containerEnv.id
    configuration: {
      ingress: {
        external: true
        targetPort: 8080
        transport: 'auto'
      }
    }
    template: {
      containers: [
        {
          name: 'agentic-devops-api'
          image: containerImage
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
          env: [
            { name: 'LOG_FORMAT', value: 'json' }
            { name: 'AZURE_OPENAI_ENDPOINT', value: openAI.properties.endpoint }
            { name: 'AZURE_OPENAI_DEPLOYMENT', value: openAIModelName }
            { name: 'AZURE_MONITOR_WORKSPACE_ID', value: logAnalytics.properties.customerId }
            { name: 'AZURE_APP_INSIGHTS_CONNECTION_STRING', value: appInsights.properties.ConnectionString }
          ]
          probes: [
            {
              type: 'Liveness'
              httpGet: { path: '/health', port: 8080 }
              initialDelaySeconds: 5
              periodSeconds: 30
            }
            {
              type: 'Readiness'
              httpGet: { path: '/ready', port: 8080 }
              initialDelaySeconds: 5
              periodSeconds: 15
            }
          ]
        }
      ]
      scale: {
        minReplicas: 1
        maxReplicas: 3
      }
    }
  }
}

// ============================================================
// Outputs
// ============================================================
output openAIEndpoint string = openAI.properties.endpoint
output openAIName string = openAI.name
output logAnalyticsWorkspaceId string = logAnalytics.properties.customerId
output appInsightsConnectionString string = appInsights.properties.ConnectionString
output keyVaultUri string = keyVault.properties.vaultUri
output storageAccountName string = storageAccount.name
output containerAppFqdn string = deployContainerApp ? containerApp.properties.configuration.ingress.fqdn : ''
