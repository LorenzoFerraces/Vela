/**
 * Public API surface — every symbol below is re-exported from the domain
 * modules in this directory (`./core`, `./containers`, `./stacks`, ...) so
 * existing `from '.../api/client'` imports keep working.
 */

export {
  ApiError,
  apiDelete,
  apiGet,
  apiPatch,
  apiPost,
  apiPostEmpty,
  apiPut,
  apiRequest,
  apiUploadFile,
  clearAccessToken,
  formatApiError,
  getAccessToken,
  getApiBaseUrl,
  getApiWebSocketUrl,
  getHealth,
  isAccountDeactivated,
  notifyUnauthorized,
  onUnauthorized,
  setAccessToken,
} from './core'

export {
  containerWriteAllowed,
  fetchContainerLogs,
  getContainerStats,
  getDeploySourceSuggestions,
  issueWsTicket,
  listContainers,
  openContainerExecWebSocket,
  openContainerLogWebSocket,
  removeContainer,
  startContainer,
  stopContainer,
  uploadVolumeFolder,
  VELA_REPLICA_OF_LABEL,
} from './containers'

export {
  listActiveDeploys,
  submitRun,
  type DeployAccepted,
  type DeployJob,
  type DeployJobError,
  type DeployJobKind,
  type DeployJobStatus,
  type DeployServiceProgress,
  type DeployServiceState,
} from './deploys'

export {
  getGithubAppConfig,
  getWebhookConfig,
  listWebhookDeliveries,
  setGithubAppConfig,
  setInstallationLink,
  setWebhookConfig,
} from './githubApp'

export { isLlmFallbackError } from './llmErrors'

export { listScalingPolicies } from './scaling'

export {
  deleteDockerfileTemplate,
  createDockerfileTemplate,
  getImageAvailability,
  listDockerfileTemplates,
  updateDockerfileTemplate,
} from './images'

export {
  analyzeGitSource,
  dryRunDeployment,
  getDeploymentDiff,
  listDeployments,
  updateDeployment,
} from './builds'

export {
  acceptProjectInvitation,
  cancelProjectInvitation,
  createProject,
  createProjectInvitation,
  getProjectComputeQuota,
  getProjectStorageQuota,
  leaveProject,
  listIncomingInvitations,
  listProjectInvitations,
  listProjectMembers,
  listProjects,
  removeProjectMember,
  rejectProjectInvitation,
  updateProjectComputeQuota,
  updateProjectMemberRole,
  updateProjectStorageQuota,
} from './projects'

export {
  clerkLogin,
  deleteAvatar,
  disconnectGithub,
  getGithubAuthorizeUrl,
  getGithubStatus,
  getGithubStatusWithRetry,
  getMe,
  listGithubRepoBranches,
  listGithubRepos,
  login,
  updateProfile,
  uploadAvatar,
} from './auth'

export {
  deleteLlmProvider,
  getAiPrefillPreferences,
  getGeminiConfigStatus,
  getLlmProvider,
  patchAiPrefillPreferences,
  putLlmProvider,
  testLlmProvider,
} from './settings'

export {
  getEmailNotificationPreferences,
  getAlertHistory,
  updateEmailNotificationPreferences,
} from './notifications'

export { exportLogs, getLogs } from './logs'

export { getAuditLog } from './audit'

export {
  createAdminUser,
  getGlobalAudit,
  listAdminUsers,
  patchAdminUser,
} from './admin'

export {
  getMetricPoints,
  getUsageSummary,
} from './metrics'

export {
  exportShowbackCsv,
  getShowback,
} from './showback'

export {
  analyzeRepo,
  createStack,
  deleteStack,
  deployStack,
  getStack,
  listStacks,
  parseManifest,
  updateStack,
} from './stacks'

export type {
  ApiRequestOptions,
  HealthResponse,
  ProjectRole,
  RunSourceKind,
  VolumeMountRequest,
} from './core'

export type {
  ContainerInfo,
  ContainerLogWebSocketOptions,
  ContainerStats,
  ContainerStatus,
  DeploySourceSuggestion,
  ExecWebSocketHandle,
  PortMapping,
  RunFromSourceRequest,
  RunFromSourceResponse,
  VolumeUploadResponse,
} from './containers'

export type {
  ScalingMetric,
  ScalingPolicyInfo,
  ScalingPolicyRequest,
} from './scaling'

export type {
  DockerfileTemplate,
  ImageAvailabilityResponse,
} from './images'

export type {
  BuildOverride,
  BuildOverrideLanguage,
  ConfigFieldDiff,
  DeploymentDiffResponse,
  DeploymentEnvDiff,
  DeploymentRecord,
  DeploymentUpdateDryRunResponse,
  DeploymentUpdateRequest,
  GitSourceAnalysis,
} from './builds'

export type {
  ComputeQuotaUpdate,
  IncomingProjectInvitation,
  Project,
  ProjectComputeQuota,
  ProjectInvitation,
  ProjectMember,
  ProjectStorageQuota,
} from './projects'

export type {
  GithubAuthorizeUrlResponse,
  GithubBranch,
  GithubRepo,
  GithubStatus,
  ListGithubReposParams,
  LoginRequest,
  TokenResponse,
  UserProfileUpdate,
  UserPublic,
  UserRole,
} from './auth'

export type {
  AiPrefillPreferences,
  AiPrefillPreferencesUpdate,
  GeminiConfigStatus,
  LlmProviderConfig,
  LlmProviderKind,
  LlmProviderTestRequest,
  LlmProviderTestResult,
  LlmProviderUpdate,
} from './settings'

export type {
  GitHubAppConfigPublic,
  GitHubAppConfigUpdate,
  WebhookConfigPublic,
  WebhookConfigUpdate,
  WebhookDeliveryPublic,
} from './githubApp'

export type {
  AlertHistoryEntry,
  EmailNotificationPreferences,
  EmailNotificationPreferencesUpdate,
} from './notifications'

export type {
  LogEntry,
  LogQueryParams,
  LogQueryResponse,
} from './logs'

export type {
  ContainerUsageEntry,
  MetricPoint,
  ProjectUsage,
  UsageSummary,
} from './metrics'

export type {
  ShowbackSummary,
  TeamShowback,
} from './showback'

export type {
  AdminUserCreate,
  AdminUserListResponse,
  AdminUserPatch,
  AdminUserPublic,
  AuditLogListResponse,
} from './admin'

export type {
  AuditLogEntry,
  AuditLogQueryParams,
  AuditLogResponse,
} from './audit'

export type {
  ManifestKind,
  ManifestParseResult,
  RepoAnalysisResult,
  RepoManifestKind,
  Stack,
  StackService,
  StackServiceCreate,
} from './stacks'
