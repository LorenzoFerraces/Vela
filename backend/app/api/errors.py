"""Map domain exceptions to HTTP responses."""

import json
import logging

from fastapi import Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.core.exceptions import (
    AccountDeactivatedError,
    AlreadyProjectMemberError,
    AnalysisError,
    ApiTokenNotFoundError,
    AuthError,
    AvatarValidationError,
    BuilderError,
    ClerkAccountAlreadyLinkedError,
    ClerkTokenError,
    CloneError,
    ContainerAlreadyRunningError,
    ContainerNotFoundError,
    ContainerNotRunningError,
    DeploymentConfigChangeRequiresRecreateError,
    DockerfileGenerationError,
    DockerfileTemplateNotFoundError,
    DuplicateDockerfileNameError,
    DuplicateInvitationError,
    DuplicateStackNameError,
    EmailAlreadyRegisteredError,
    GitHubAccountAlreadyLinkedError,
    GitHubAPIError,
    GitHubAppNotConfiguredError,
    GitHubNotConnectedError,
    GitHubOAuthError,
    GitSourceAnalysisError,
    ImageBuildError,
    ImageNotFoundError,
    IntegrationConfigurationError,
    IntegrationError,
    InvalidCredentialsError,
    InvalidVolumeUploadPathError,
    InvitationAlreadyRespondedError,
    InvitationNotFoundError,
    LlmCallError,
    LlmNotConfiguredError,
    LlmProviderConfigError,
    LlmProviderError,
    ManifestParseError,
    NeedsBuildOverrideError,
    NotAuthenticatedError,
    ObjectStorageError,
    OrchestratorError,
    PermissionDeniedError,
    PreviewSecretForbiddenError,
    ProjectAccessDeniedError,
    ProjectError,
    ProjectMemberNotFoundError,
    ProjectNotFoundError,
    ProviderConnectionError,
    RegistrationDisabledError,
    RegistryAccessDeniedError,
    ResourceLimitError,
    RouteConfigurationError,
    RouteNotFoundError,
    SecretNotFoundError,
    SecretVersionNotFoundError,
    StackCompositionCycleError,
    StackNotFoundError,
    TeamComputeQuotaError,
    TeamComputeQuotaExceededError,
    TeamStorageQuotaError,
    TrafficRouterError,
    UnsupportedLanguageError,
    UnsupportedProjectError,
    UserNotRegisteredError,
    VelaError,
    VolumeUploadNotFoundError,
    WebhookReplayError,
    WebhookRepoNotVerifiableError,
    WebhookRouteConflictError,
    WebhookSignatureError,
    WebhookVerificationUnavailableError,
)

logger = logging.getLogger(__name__)


def _project_error_payload(exc: ProjectError, error_code: str) -> dict[str, str]:
    return {"error": error_code, "detail": str(exc)}


class _validation_error_response(JSONResponse):
    """422 response that tolerates non-finite floats in pydantic's echoed input."""
    # ponytail: pydantic echoes non-finite inputs (inf/nan) into 422 details; starlette's renderer rejects them
    def render(self, content) -> bytes:
        """Serialize with allow_nan so inf/nan values in error details do not raise."""
        return json.dumps(
            content,
            ensure_ascii=False,
            allow_nan=True,
            indent=None,
            separators=(",", ":"),
        ).encode("utf-8")


def register_exception_handlers(app) -> None:
    """
    Register exception handlers on a FastAPI application that translate Vela domain errors into JSON HTTP responses.

    Each installed handler maps a VelaError subclass (and related exceptions) to an appropriate HTTP status code and JSON response body (for some exceptions the handler uses the exception's api_response_content()). The registered handlers also add authentication headers where applicable.

    Parameters:
        app (FastAPI): The FastAPI application on which to register the exception handlers.
    """

    @app.exception_handler(RequestValidationError)
    async def request_validation_error_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """Return a 422 response with jsonable-encoded validation errors."""
        return _validation_error_response(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"detail": jsonable_encoder(exc.errors())},
        )

    @app.exception_handler(ImageNotFoundError)
    async def image_not_found_handler(
        _request: Request, exc: ImageNotFoundError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=exc.api_response_content(),
        )

    @app.exception_handler(RegistryAccessDeniedError)
    async def registry_access_denied_handler(
        _request: Request, exc: RegistryAccessDeniedError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content=exc.api_response_content(),
        )

    @app.exception_handler(ProjectNotFoundError)
    @app.exception_handler(ProjectMemberNotFoundError)
    @app.exception_handler(InvitationNotFoundError)
    async def project_not_found_handler(
        _request: Request, exc: ProjectError
    ) -> JSONResponse:
        codes = {
            ProjectNotFoundError: "project_not_found",
            ProjectMemberNotFoundError: "project_member_not_found",
            InvitationNotFoundError: "invitation_not_found",
        }
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=_project_error_payload(exc, codes[type(exc)]),
        )

    @app.exception_handler(ProjectAccessDeniedError)
    async def project_access_denied_handler(
        _request: Request, exc: ProjectAccessDeniedError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content=_project_error_payload(exc, "project_access_denied"),
        )

    @app.exception_handler(UserNotRegisteredError)
    async def user_not_registered_handler(
        _request: Request, exc: UserNotRegisteredError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=_project_error_payload(exc, "user_not_registered"),
        )

    @app.exception_handler(AlreadyProjectMemberError)
    @app.exception_handler(DuplicateInvitationError)
    @app.exception_handler(InvitationAlreadyRespondedError)
    async def project_conflict_handler(
        _request: Request, exc: ProjectError
    ) -> JSONResponse:
        codes = {
            AlreadyProjectMemberError: "already_project_member",
            DuplicateInvitationError: "duplicate_invitation",
            InvitationAlreadyRespondedError: "invitation_already_responded",
        }
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content=_project_error_payload(exc, codes[type(exc)]),
        )

    @app.exception_handler(RouteNotFoundError)
    @app.exception_handler(ApiTokenNotFoundError)
    @app.exception_handler(ContainerNotFoundError)
    @app.exception_handler(DockerfileTemplateNotFoundError)
    @app.exception_handler(VolumeUploadNotFoundError)
    async def not_found_handler(_request: Request, exc: VelaError) -> JSONResponse:
        """
        Produce a 404 Not Found JSON response for the given domain error.

        Parameters:
            _request (Request): The incoming HTTP request (unused).
            exc (VelaError): The domain error to convert into the response.

        Returns:
            JSONResponse: Response with HTTP 404 and body `{"detail": str(exc)}`.
        """
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"detail": str(exc)},
        )

    @app.exception_handler(ContainerAlreadyRunningError)
    @app.exception_handler(ContainerNotRunningError)
    @app.exception_handler(DuplicateDockerfileNameError)
    @app.exception_handler(DuplicateStackNameError)
    @app.exception_handler(WebhookRouteConflictError)
    async def conflict_handler(_request: Request, exc: VelaError) -> JSONResponse:
        """
        Map a domain conflict error to an HTTP 409 Conflict JSON response.

        Parameters:
            _request (Request): Incoming request (unused).
            exc (VelaError): Domain-layer error whose message will be placed in the response `detail`.

        Returns:
            JSONResponse: Response with status code 409 and body `{"detail": str(exc)}`.
        """
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc)},
        )

    @app.exception_handler(ResourceLimitError)
    @app.exception_handler(InvalidVolumeUploadPathError)
    @app.exception_handler(AvatarValidationError)
    async def bad_request_handler(_request: Request, exc: VelaError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": str(exc)},
        )

    @app.exception_handler(UnsupportedProjectError)
    async def unsupported_project_handler(
        _request: Request, exc: UnsupportedProjectError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": str(exc)},
        )

    @app.exception_handler(TeamStorageQuotaError)
    async def team_storage_quota_error_handler(
        _request: Request, exc: TeamStorageQuotaError
    ) -> JSONResponse:
        """Return a 400 response with the team storage quota message."""
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": str(exc)},
        )

    @app.exception_handler(TeamComputeQuotaExceededError)
    async def team_compute_quota_exceeded_handler(
        _request: Request, exc: TeamComputeQuotaExceededError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc), "code": "team_compute_quota_exceeded"},
        )

    @app.exception_handler(TeamComputeQuotaError)
    async def team_compute_quota_error_handler(
        _request: Request, exc: TeamComputeQuotaError
    ) -> JSONResponse:
        """Return a 400 response with the team compute quota message."""
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": str(exc)},
        )

    @app.exception_handler(SecretNotFoundError)
    @app.exception_handler(SecretVersionNotFoundError)
    async def secret_not_found_handler(
        _request: Request, exc: VelaError
    ) -> JSONResponse:
        """Return a 404 for a missing secret or secret version."""
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"detail": str(exc)},
        )

    @app.exception_handler(PreviewSecretForbiddenError)
    @app.exception_handler(WebhookSignatureError)
    @app.exception_handler(WebhookReplayError)
    async def preview_and_webhook_bad_request_handler(
        _request: Request, exc: VelaError
    ) -> JSONResponse:
        """Return a 400 for forbidden preview secrets and invalid webhooks."""
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": str(exc)},
        )

    @app.exception_handler(WebhookRepoNotVerifiableError)
    async def webhook_repo_not_verifiable_handler(
        _request: Request, exc: WebhookRepoNotVerifiableError
    ) -> JSONResponse:
        """Return 403 when GitHub does not confirm a webhook repo claim."""
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"detail": str(exc)},
        )

    @app.exception_handler(WebhookVerificationUnavailableError)
    async def webhook_verification_unavailable_handler(
        _request: Request, exc: WebhookVerificationUnavailableError
    ) -> JSONResponse:
        """Return 503 when GitHub cannot verify a webhook repo claim right now."""
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": str(exc)},
        )

    @app.exception_handler(DeploymentConfigChangeRequiresRecreateError)
    async def config_change_requires_recreate_handler(
        _request: Request, exc: DeploymentConfigChangeRequiresRecreateError
    ) -> JSONResponse:
        """Return a 400 listing fields that require recreating the deployment."""
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": str(exc)},
        )

    @app.exception_handler(GitHubAppNotConfiguredError)
    async def github_app_not_configured_handler(
        _request: Request, _exc: GitHubAppNotConfiguredError
    ) -> JSONResponse:
        """Return 503 when no GitHub App credentials are configured."""
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": "GitHub App is not configured"},
        )

    @app.exception_handler(NeedsBuildOverrideError)
    async def needs_build_override_handler(
        _request: Request, exc: NeedsBuildOverrideError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content=exc.api_response_content(),
        )

    @app.exception_handler(RouteConfigurationError)
    @app.exception_handler(ImageBuildError)
    async def image_build_handler(_request: Request, exc: VelaError) -> JSONResponse:
        payload: dict = {"detail": str(exc)}
        if isinstance(exc, ImageBuildError):
            payload["build_log"] = exc.build_log or None
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content=payload,
        )

    @app.exception_handler(ProviderConnectionError)
    async def provider_connection_handler(
        _request: Request, exc: VelaError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": str(exc)},
        )

    @app.exception_handler(UnsupportedLanguageError)
    @app.exception_handler(CloneError)
    @app.exception_handler(AnalysisError)
    @app.exception_handler(DockerfileGenerationError)
    async def builder_subclass_handler(
        _request: Request, exc: BuilderError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"detail": str(exc)},
        )

    @app.exception_handler(BuilderError)
    async def builder_handler(_request: Request, exc: BuilderError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"detail": str(exc)},
        )

    @app.exception_handler(TrafficRouterError)
    async def traffic_router_handler(
        _request: Request, exc: TrafficRouterError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": str(exc)},
        )

    @app.exception_handler(OrchestratorError)
    async def orchestrator_handler(
        _request: Request, exc: OrchestratorError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": str(exc)},
        )

    @app.exception_handler(EmailAlreadyRegisteredError)
    async def email_already_registered_handler(
        _request: Request, exc: EmailAlreadyRegisteredError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc)},
        )

    @app.exception_handler(AccountDeactivatedError)
    async def account_deactivated_handler(
        _request: Request, exc: AccountDeactivatedError
    ) -> JSONResponse:
        """Return a 403 response tagged with the account_deactivated code."""
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={
                "detail": str(exc),
                "code": "account_deactivated",
            },
        )

    @app.exception_handler(RegistrationDisabledError)
    async def registration_disabled_handler(
        _request: Request, exc: RegistrationDisabledError
    ) -> JSONResponse:
        """Return a 403 response saying registration is disabled."""
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"detail": str(exc)},
        )

    @app.exception_handler(PermissionDeniedError)
    async def permission_denied_handler(
        _request: Request, exc: PermissionDeniedError
    ) -> JSONResponse:
        """Return a 403 response with the permission error message."""
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"detail": str(exc)},
        )

    @app.exception_handler(InvalidCredentialsError)
    @app.exception_handler(NotAuthenticatedError)
    async def auth_unauthorized_handler(
        _request: Request, exc: AuthError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"detail": str(exc)},
            headers={"WWW-Authenticate": "Bearer"},
        )

    @app.exception_handler(AuthError)
    async def auth_handler(_request: Request, exc: AuthError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"detail": str(exc)},
            headers={"WWW-Authenticate": "Bearer"},
        )

    @app.exception_handler(GitHubNotConnectedError)
    async def github_not_connected_handler(
        _request: Request, exc: GitHubNotConnectedError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc), "code": "github_not_connected"},
        )

    @app.exception_handler(GitHubAccountAlreadyLinkedError)
    async def github_account_already_linked_handler(
        _request: Request, exc: GitHubAccountAlreadyLinkedError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc), "code": "github_account_already_linked"},
        )

    @app.exception_handler(GitHubOAuthError)
    async def github_oauth_handler(
        _request: Request, exc: GitHubOAuthError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": str(exc), "reason": exc.reason},
        )

    @app.exception_handler(GitHubAPIError)
    async def github_api_handler(
        _request: Request, exc: GitHubAPIError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY,
            content={"detail": str(exc)},
        )

    @app.exception_handler(ObjectStorageError)
    async def object_storage_handler(
        _request: Request, exc: ObjectStorageError
    ) -> JSONResponse:
        logger.error("Object storage error: %s", exc, exc_info=exc)
        return JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY,
            content={"detail": "Storage service unavailable."},
        )

    @app.exception_handler(GitSourceAnalysisError)
    @app.exception_handler(LlmCallError)
    @app.exception_handler(LlmNotConfiguredError)
    async def llm_analysis_handler(
        _request: Request, exc: VelaError
    ) -> JSONResponse:
        """Return a 503 response for LLM and git-source analysis failures."""
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": str(exc)},
        )

    @app.exception_handler(LlmProviderError)
    async def llm_provider_error_handler(
        _request: Request, exc: LlmProviderError
    ) -> JSONResponse:
        """Return a 502 response with the provider error and fallback flag."""
        return JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY,
            content={
                "detail": str(exc),
                "fallback_available": exc.fallback_available,
            },
        )

    @app.exception_handler(LlmProviderConfigError)
    async def llm_provider_config_error_handler(
        _request: Request, exc: LlmProviderConfigError
    ) -> JSONResponse:
        """Return a 400 response for invalid LLM provider configuration."""
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": str(exc)},
        )

    @app.exception_handler(IntegrationConfigurationError)
    async def integration_config_handler(
        _request: Request, exc: IntegrationConfigurationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": str(exc)},
        )

    @app.exception_handler(ClerkTokenError)
    async def clerk_token_handler(
        _request: Request, exc: ClerkTokenError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": str(exc)},
        )

    @app.exception_handler(ClerkAccountAlreadyLinkedError)
    async def clerk_linked_handler(
        _request: Request, exc: ClerkAccountAlreadyLinkedError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc)},
        )

    @app.exception_handler(IntegrationError)
    async def integration_handler(
        _request: Request, exc: IntegrationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY,
            content={"detail": str(exc)},
        )

    @app.exception_handler(StackNotFoundError)
    async def handle_stack_not_found(
        _request: Request, exc: StackNotFoundError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND, content={"detail": str(exc)}
        )

    @app.exception_handler(StackCompositionCycleError)
    async def handle_stack_cycle(
        _request: Request, exc: StackCompositionCycleError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc), "stack_names": exc.stack_names},
        )

    @app.exception_handler(ManifestParseError)
    async def manifest_parse_handler(
        _request: Request, exc: ManifestParseError
    ) -> JSONResponse:
        """Return a 400 response with the manifest parse error detail."""
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST, content={"detail": str(exc)}
        )

    @app.exception_handler(VelaError)
    async def vela_handler(_request: Request, exc: VelaError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": str(exc)},
        )
