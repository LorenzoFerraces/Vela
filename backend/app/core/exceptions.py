from app.core.build.image_not_found_payload import image_not_found_api_content
from app.core.build.registry_access_payload import registry_access_denied_api_content
from app.core.url_display import sanitize_url_for_display


class VelaError(Exception):
    """Base exception for all Vela errors."""


# ---------------------------------------------------------------------------
# Orchestrator errors
# ---------------------------------------------------------------------------


class OrchestratorError(VelaError):
    """Base exception for container orchestration failures."""


class ContainerNotFoundError(OrchestratorError):
    def __init__(self, container_id: str) -> None:
        self.container_id = container_id
        super().__init__(f"Container not found: {container_id}")


class ImageNotFoundError(OrchestratorError):
    """Raised when an image reference cannot be resolved locally or on a registry."""

    def __init__(self, image: str, *, registry_message: str | None = None) -> None:
        self.image = image
        self.registry_message = registry_message
        self._api_content = image_not_found_api_content(
            image, registry_detail=registry_message
        )
        super().__init__(str(self._api_content["detail"]))

    def api_response_content(self) -> dict[str, object]:
        """Structured fields for JSON error responses (404)."""
        return dict(self._api_content)


class RegistryAccessDeniedError(OrchestratorError):
    """Raised when the registry returns 401/403 for a manifest or pull (auth / rate limit / policy)."""

    def __init__(self, image: str, *, registry_message: str | None = None) -> None:
        self.image = image
        self.registry_message = registry_message
        self._api_content = registry_access_denied_api_content(
            image, registry_detail=registry_message
        )
        super().__init__(str(self._api_content["detail"]))

    def api_response_content(self) -> dict[str, object]:
        """Structured fields for JSON error responses (403)."""
        return dict(self._api_content)


class ContainerAlreadyRunningError(OrchestratorError):
    def __init__(self, container_id: str) -> None:
        self.container_id = container_id
        super().__init__(f"Container is already running: {container_id}")


class ContainerNotRunningError(OrchestratorError):
    def __init__(self, container_id: str) -> None:
        self.container_id = container_id
        super().__init__(f"Container is not running: {container_id}")


class ImageBuildError(OrchestratorError):
    def __init__(self, message: str, build_log: str = "") -> None:
        self.build_log = build_log
        super().__init__(message)


class ResourceLimitError(OrchestratorError):
    pass


class VolumeUploadTooLargeError(ResourceLimitError):
    """Uploaded folder exceeds the platform size limit."""


class VolumeUploadQuotaExceededError(ResourceLimitError):
    """User has reached the total volume upload storage quota."""


class TeamStorageQuotaExceededError(ResourceLimitError):
    """A deployment or upload would push the team over its storage quota."""


class TeamStorageQuotaError(VelaError):
    """Invalid team storage quota value (e.g. above the platform limit)."""


class TeamComputeQuotaExceededError(ResourceLimitError):
    """A deploy or scale would push the team over its compute quota."""


class TeamComputeQuotaError(ResourceLimitError):
    """A compute quota value is invalid or above the platform ceiling."""


class VolumeUploadNotFoundError(VelaError):
    """Referenced volume upload does not exist for this user."""


class InvalidVolumeUploadPathError(VelaError):
    """Uploaded file path is unsafe or invalid."""


class ProviderConnectionError(OrchestratorError):
    """Cannot reach the container runtime (Docker daemon, k8s API, etc.)."""


# ---------------------------------------------------------------------------
# Builder errors
# ---------------------------------------------------------------------------


class BuilderError(VelaError):
    """Base exception for image-building failures."""


class UnsupportedLanguageError(BuilderError):
    def __init__(self, language: str) -> None:
        self.language = language
        super().__init__(f"No Dockerfile template available for language: {language}")


class UnsupportedProjectError(VelaError):
    """No Dockerfile and no recognized project markers (e.g. package.json)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


class NeedsBuildOverrideError(BuilderError):
    """Detection failed; client should collect a BuildOverride via modal."""

    code = "needs_build_override"

    def __init__(self, message: str) -> None:
        super().__init__(message)

    def api_response_content(self) -> dict[str, object]:
        return {"code": self.code, "detail": str(self)}


class CloneError(BuilderError):
    def __init__(self, git_url: str, message: str) -> None:
        self.git_url = sanitize_url_for_display(git_url)
        super().__init__(f"Failed to clone {self.git_url}: {message}")


class AnalysisError(BuilderError):
    def __init__(self, path: str, message: str) -> None:
        self.path = path
        super().__init__(f"Project analysis failed for {path}: {message}")


class GitSourceAnalysisError(BuilderError):
    """Gemini or repository analysis for deploy pre-fill failed."""


class LlmNotConfiguredError(VelaError):
    """No supported LLM provider is configured."""


class LlmCallError(VelaError):
    """An LLM provider request or response failed."""


class LlmProviderError(VelaError):
    """A user-configured LLM provider failed; the server default may still work."""

    def __init__(self, message: str, *, fallback_available: bool) -> None:
        """Store whether the server default can still serve as fallback."""
        super().__init__(message)
        self.fallback_available = fallback_available


class LlmProviderConfigError(VelaError):
    """User LLM provider settings are invalid or incomplete."""


class DockerfileGenerationError(BuilderError):
    def __init__(self, language: str, message: str) -> None:
        self.language = language
        super().__init__(f"Dockerfile generation failed for {language}: {message}")


# ---------------------------------------------------------------------------
# Traffic / edge routing errors
# ---------------------------------------------------------------------------


class TrafficRouterError(VelaError):
    """Edge HTTP routing failures (misconfiguration, I/O, unsupported backend)."""


class RouteNotFoundError(VelaError):
    def __init__(self, route_id: str) -> None:
        self.route_id = route_id
        super().__init__(f"Route not found: {route_id}")


class RouteConfigurationError(VelaError):
    """Invalid route specification (client-facing)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


# ---------------------------------------------------------------------------
# Auth errors
# ---------------------------------------------------------------------------


class AuthError(VelaError):
    """Base exception for authentication failures."""


class EmailAlreadyRegisteredError(AuthError):
    def __init__(self, email: str) -> None:
        self.email = email
        super().__init__("That email is already registered.")


class InvalidCredentialsError(AuthError):
    def __init__(self) -> None:
        super().__init__("Invalid email or password.")


class NotAuthenticatedError(AuthError):
    def __init__(self, message: str = "Not authenticated.") -> None:
        """
        Initialize the NotAuthenticatedError with an optional custom message.

        Parameters:
            message (str): Error message to use for this exception. Defaults to "Not authenticated."
        """
        super().__init__(message)


class AccountDeactivatedError(AuthError):
    """Raised when a deactivated account tries to authenticate."""
    def __init__(self, message: str = "Account deactivated.") -> None:
        """Initialize with an optional custom deactivated message."""
        super().__init__(message)


class RegistrationDisabledError(AuthError):
    """Raised when new signups are disabled."""
    def __init__(self) -> None:
        """Initialize with the fixed registration-disabled message."""
        super().__init__("Registration disabled")


class PermissionDeniedError(AuthError):
    """Raised when the caller's role forbids the action."""
    def __init__(self, message: str = "You do not have permission to perform this action.") -> None:
        """Initialize with an optional custom permission message."""
        super().__init__(message)


class ApiTokenNotFoundError(VelaError):
    """Raised when a personal access token does not exist for the caller."""


# ---------------------------------------------------------------------------
# User library (Dockerfile templates)
# ---------------------------------------------------------------------------


class UserLibraryError(VelaError):
    """Base exception for per-user Dockerfile template operations."""


class DockerfileTemplateNotFoundError(UserLibraryError):
    def __init__(self, template_id: str) -> None:
        """
        Initialize an exception for a missing Dockerfile template.

        Parameters:
            template_id (str): Identifier of the Dockerfile template that was not found. The exception message will be "Dockerfile template not found: {template_id}".
        """
        self.template_id = template_id
        super().__init__(f"Dockerfile template not found: {template_id}")


class DuplicateDockerfileNameError(UserLibraryError):
    def __init__(self, name: str) -> None:
        """
        Initialize the error for attempting to create a Dockerfile template with a name that already exists.

        Parameters:
            name (str): The duplicate Dockerfile template name.
        """
        self.name = name
        super().__init__(f"You already have a Dockerfile template named {name!r}.")


# ---------------------------------------------------------------------------
# Object storage / profile avatars
# ---------------------------------------------------------------------------


class ObjectStorageError(VelaError):
    """Base exception for blob storage failures."""


class AvatarValidationError(VelaError):
    """Raised when an uploaded avatar fails validation."""


# ---------------------------------------------------------------------------
# Third-party integrations (GitHub OAuth)
# ---------------------------------------------------------------------------


class IntegrationError(VelaError):
    """Base exception for third-party integration failures (OAuth providers, etc.)."""


class IntegrationConfigurationError(IntegrationError):
    """The server is missing configuration required to talk to a provider."""


class GitHubNotConnectedError(IntegrationError):
    def __init__(
        self, message: str = "Connect your GitHub account in Settings first."
    ) -> None:
        super().__init__(message)


class GitHubOAuthError(IntegrationError):
    """Failure during the GitHub OAuth handshake (bad code, denied, expired state, ...)."""

    def __init__(self, reason: str, message: str | None = None) -> None:
        self.reason = reason
        super().__init__(message or f"GitHub authorization failed ({reason}).")


class GitHubAPIError(IntegrationError):
    """A call to the GitHub REST API failed."""

    def __init__(self, message: str = "GitHub request failed.") -> None:
        super().__init__(message)


class ClerkTokenError(IntegrationError):
    """Clerk token verification failed (bad signature, expired, missing claims)."""

    def __init__(self, message: str = "Clerk authentication failed.") -> None:
        super().__init__(message)


class GitHubAccountAlreadyLinkedError(IntegrationError):
    """This GitHub account is already stored for a different Vela user."""

    def __init__(
        self,
        message: str = (
            "This GitHub account is already connected to another Vela user. "
            "Disconnect it from the other account first, or sign in as that user."
        ),
    ) -> None:
        super().__init__(message)


class ClerkAccountAlreadyLinkedError(IntegrationError):
    """This Clerk account is already stored for a different Vela user."""

    def __init__(
        self,
        message: str = (
            "This Clerk account is already connected to another Vela user. "
            "Sign in as that user instead."
        ),
    ) -> None:
        super().__init__(message)


# ---------------------------------------------------------------------------
# Team / project errors
# ---------------------------------------------------------------------------


class ProjectError(VelaError):
    """Base exception for project and team operations."""


class ProjectNotFoundError(ProjectError):
    def __init__(self, project_id: str) -> None:
        self.project_id = project_id
        super().__init__("Requested project not found.")


class ProjectMemberNotFoundError(ProjectError):
    def __init__(self, project_id: str, user_id: str) -> None:
        self.project_id = project_id
        self.user_id = user_id
        super().__init__("Not a member of the project.")


class ProjectAccessDeniedError(ProjectError):
    def __init__(
        self, message: str = "You do not have permission for this project action."
    ) -> None:
        super().__init__(message)


class UserNotRegisteredError(ProjectError):
    def __init__(self, email: str) -> None:
        self.email = email
        super().__init__("No registered user found for the provided email.")


class InvitationNotFoundError(ProjectError):
    def __init__(self, invitation_id: str) -> None:
        self.invitation_id = invitation_id
        super().__init__("Invitation not found.")


class InvitationAlreadyRespondedError(ProjectError):
    def __init__(self, invitation_id: str) -> None:
        self.invitation_id = invitation_id
        super().__init__("Invitation is no longer pending.")


class DuplicateInvitationError(ProjectError):
    def __init__(self, email: str) -> None:
        self.email = email
        super().__init__("A pending invitation already exists.")


class AlreadyProjectMemberError(ProjectError):
    def __init__(self, email: str) -> None:
        self.email = email
        super().__init__("User is already a member of this project.")


# ---------------------------------------------------------------------------
# Stack errors
# ---------------------------------------------------------------------------


class StackError(VelaError):
    """Base exception for stack operations."""


class StackNotFoundError(StackError):
    def __init__(self, stack_id: str) -> None:
        self.stack_id = stack_id
        super().__init__(f"Stack not found: {stack_id}")


class StackCompositionCycleError(StackError):
    def __init__(self, stack_names: list[str]) -> None:
        self.stack_names = stack_names
        super().__init__(f"Cycle detected in stack composition: {' → '.join(stack_names)}")


class ManifestParseError(StackError):
    """Uploaded/checked-in manifest could not be recognized or parsed."""


class DuplicateStackNameError(StackError):
    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"Stack name already exists: {name}")


# ---------------------------------------------------------------------------
# Secrets, GitHub App / webhooks, and deploy lifecycle errors
# ---------------------------------------------------------------------------


class SecretNotFoundError(VelaError):
    """A named secret does not exist in the requested scope."""


class SecretVersionNotFoundError(VelaError):
    """The requested immutable secret version does not exist."""


class DeploymentConfigChangeRequiresRecreateError(VelaError):
    """A config update changes an identity/topology field and needs recreation."""


class GitHubAppNotConfiguredError(VelaError):
    """No GitHub App credentials are configured."""


class WebhookSignatureError(VelaError):
    """Webhook HMAC signature is invalid."""


class WebhookReplayError(VelaError):
    """A webhook delivery id was seen before."""


class WebhookRouteConflictError(VelaError):
    """Another project already routes the same repository for that installation."""


class WebhookRepoNotVerifiableError(VelaError):
    """GitHub does not confirm the claimed repo for the installation or the claimer."""


class WebhookVerificationUnavailableError(VelaError):
    """GitHub cannot verify a repository claim right now; retry later."""


class PreviewSecretForbiddenError(VelaError):
    """A preview deploy attempted to use a production secret or env value."""
