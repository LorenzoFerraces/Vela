"""HTTP request/response models (API layer)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from app.core.auth.enums import UserRole
from app.core.containers.volume_uploads import (
    VOLUME_UPLOAD_MAX_BYTES,
    VOLUME_UPLOAD_USER_QUOTA_BYTES,
)
from app.core.models import (
    MIN_ENFORCEABLE_CPU_CORES,
    BuildOverride,
    ContainerInfo,
    HealthCheckConfig,
    ProjectSource,
    RestartPolicy,
    ScalingPolicyConfig,
    ScalingPolicyInfo,
    validate_finite_number,
)
from app.core.security.outbound_url import validate_outbound_url


class VolumeMountRequest(BaseModel):
    """Read-only volume mount from a user-uploaded folder."""

    upload_id: uuid.UUID = Field(
        ...,
        description="Identifier returned by POST /api/containers/volume-uploads.",
    )
    target: str = Field(
        ...,
        description="Absolute path inside the container where the folder is mounted.",
    )

    @field_validator("target")
    @classmethod
    def target_must_be_absolute_path(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed.startswith("/"):
            msg = "Volume target must be an absolute path starting with '/'."
            raise ValueError(msg)
        return trimmed


class VolumeUploadResponse(BaseModel):
    upload_id: uuid.UUID
    folder_name: str
    total_bytes: int
    file_count: int
    max_bytes: int = Field(
        default=VOLUME_UPLOAD_MAX_BYTES,
        description="Maximum allowed size per folder upload in bytes.",
    )
    user_quota_bytes: int = Field(
        default=VOLUME_UPLOAD_USER_QUOTA_BYTES,
        description="Maximum total volume upload storage per user in bytes.",
    )
    user_used_bytes: int = Field(
        ...,
        description="Total bytes stored for this user after this upload.",
    )


class RunFromSourceRequest(BaseModel):
    """Run a container from a registry image, Git URL, or saved Dockerfile template."""

    source_kind: Literal["image", "git", "dockerfile_template"] | None = Field(
        default=None,
        description="Explicit deploy source; when omitted, ``source`` is inferred.",
    )
    source: str | None = Field(
        default=None,
        min_length=1,
        max_length=2048,
        description="Legacy: image ref or Git URL (used when ``source_kind`` is omitted).",
    )
    image_ref: str | None = Field(
        default=None,
        min_length=1,
        max_length=2048,
        description="Registry image when ``source_kind`` is ``image``.",
    )
    git_url: str | None = Field(
        default=None,
        min_length=1,
        max_length=2048,
        description="Git clone URL when ``source_kind`` is ``git``.",
    )
    dockerfile_template_id: uuid.UUID | None = Field(
        default=None,
        description="Saved Dockerfile template when ``source_kind`` is ``dockerfile_template``.",
    )
    container_name: str | None = Field(
        default=None,
        max_length=128,
        description="Optional Docker container name.",
    )
    host_port: int | None = Field(
        default=None,
        ge=1,
        le=65535,
        description="If set, publish this host port to container_port (TCP).",
    )
    container_port: int = Field(
        default=80,
        ge=1,
        le=65535,
        description=(
            "Port the application listens on inside the container. When host_port is set, "
            "Docker publishes host_port→this port. When host_port is omitted, Traefik still "
            "forwards to this port on the container network."
        ),
    )
    git_branch: str = Field(
        default="main",
        max_length=256,
        description="Branch to clone when source is a Git URL.",
    )
    route_host: str | None = Field(
        default=None,
        max_length=253,
        description="If set, register a Traefik route for this hostname after the container starts.",
    )
    route_path_prefix: str = Field(
        default="/",
        max_length=512,
        description="URL path prefix for the Traefik route.",
    )
    route_tls: bool = Field(
        default=False,
        description="Enable TLS on the generated Traefik router (matches static entrypoints).",
    )
    public_route: bool = Field(
        default=False,
        description=(
            "If true, server allocates a hostname under VELA_PUBLIC_ROUTE_DOMAIN; "
            "route_host from this request is ignored."
        ),
    )
    env_vars: dict[str, str] = Field(
        default_factory=dict,
        description="Environment variables injected into the container at start.",
    )
    command: list[str] | None = Field(
        default=None,
        description="Optional command override (Docker CMD) when starting the container.",
    )
    project_id: uuid.UUID | None = Field(
        default=None,
        description="Target project for deploy; defaults to the caller's personal project.",
    )
    volumes: list[VolumeMountRequest] = Field(
        default_factory=list,
        description="Read-only mounts from user-uploaded folders.",
    )
    scaling_policy: ScalingPolicyConfig | None = Field(
        default=None,
        description="When set, persist an auto-scaling policy for this container after deploy.",
    )
    build_override: BuildOverride | None = Field(
        default=None,
        description="Manual language / build settings when auto-detection is insufficient.",
    )
    cpu_limit: float | None = Field(
        default=None,
        ge=MIN_ENFORCEABLE_CPU_CORES,
        le=64,
        description="CPU limit in cores (e.g. 0.5 for half a core).",
    )
    memory_limit: int | None = Field(
        default=None,
        gt=0,
        le=65536,
        description="Memory limit in MB.",
    )

    @field_validator("env_vars")
    @classmethod
    def validate_env_vars(cls, value: dict[str, str]) -> dict[str, str]:
        validated: dict[str, str] = {}
        original_keys_by_trimmed: dict[str, str] = {}
        for key, env_value in value.items():
            trimmed_key = key.strip()
            if not trimmed_key:
                msg = "Environment variable keys cannot be empty."
                raise ValueError(msg)
            if len(trimmed_key) > 256:
                msg = "Environment variable keys cannot exceed 256 characters."
                raise ValueError(msg)
            if trimmed_key in original_keys_by_trimmed:
                prior_key = original_keys_by_trimmed[trimmed_key]
                msg = (
                    f"Duplicate environment variable keys after trimming: "
                    f"{prior_key!r} and {key!r} both map to {trimmed_key!r}."
                )
                raise ValueError(msg)
            original_keys_by_trimmed[trimmed_key] = key
            validated[trimmed_key] = env_value
        return validated

    @field_validator("command")
    @classmethod
    def validate_command(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        tokens = [token.strip() for token in value if token.strip()]
        if not tokens:
            msg = "command must contain at least one non-empty token when provided."
            raise ValueError(msg)
        return tokens

    @field_validator("route_path_prefix")
    @classmethod
    def route_path_prefix_must_start_with_slash(cls, value: str) -> str:
        """
        Validate that a Traefik route path prefix begins with a leading '/'.

        Parameters:
            value (str): The route path prefix to validate.

        Returns:
            str: The validated route path prefix (returned unchanged) if it starts with '/'.

        Raises:
            ValueError: If `value` does not start with '/'.
        """
        if not value.startswith("/"):
            msg = "route_path_prefix must start with '/'"
            raise ValueError(msg)
        return value

    @field_validator("cpu_limit", mode="before")
    @classmethod
    def cpu_limit_must_be_finite(
        cls, value: float | str | None
    ) -> float | str | None:
        """Reject non-finite CPU limits (NaN and infinities) before coercion."""
        return validate_finite_number(value)

    @model_validator(mode="after")
    def validate_source_fields(self) -> RunFromSourceRequest:
        """
        Validate and normalize the request's source fields and enforce mode-specific requirements.

        If `source_kind` is omitted, infer the kind from the legacy `source` value and return a copy with `source_kind` set and the appropriate field (`git_url` or `image_ref`) populated with the trimmed legacy value. If `source_kind` is `"image"` or `"git"`, ensure the respective field (`image_ref` or `git_url`) is present (or fall back to `source`), trim it, and return a copy with that field set. If `source_kind` is `"dockerfile_template"`, ensure `dockerfile_template_id` is provided.

        Returns:
            RunFromSourceRequest: A validated and possibly normalized copy of the request model.

        Raises:
            ValueError: When a required source field is missing or empty for the selected deployment kind.
        """
        kind = self.source_kind
        if kind is None:
            legacy = (self.source or "").strip()
            if not legacy:
                raise ValueError("source is required when source_kind is omitted.")
            if legacy.startswith(("git@", "http://", "https://", "ssh://")):
                return self.model_copy(
                    update={"source_kind": "git", "git_url": legacy},
                )
            return self.model_copy(
                update={"source_kind": "image", "image_ref": legacy},
            )
        if kind == "image":
            ref = (self.image_ref or self.source or "").strip()
            if not ref:
                raise ValueError("image_ref or source is required for image deploy.")
            return self.model_copy(update={"image_ref": ref})
        if kind == "git":
            url = (self.git_url or self.source or "").strip()
            if not url:
                raise ValueError("git_url or source is required for git deploy.")
            return self.model_copy(update={"git_url": url})
        if self.dockerfile_template_id is None:
            raise ValueError(
                "dockerfile_template_id is required for dockerfile_template deploy."
            )
        return self

    @model_validator(mode="after")
    def validate_volume_targets_unique(self) -> RunFromSourceRequest:
        targets = [mount.target.rstrip("/") for mount in self.volumes]
        if len(targets) != len(set(targets)):
            raise ValueError("Duplicate volume target paths are not allowed.")
        return self


class ImageSuggestion(BaseModel):
    """One autocomplete candidate for a registry image reference."""

    ref: str = Field(
        ..., description="Suggested image reference (may omit implicit :latest)."
    )
    pull_count: int | None = Field(
        default=None,
        description="Docker Hub pull count when ``source`` is ``registry`` and Hub returned it.",
    )
    source: Literal["local", "registry"] = Field(
        ...,
        description="Whether the hint came from the local engine or Docker Hub search.",
    )


class ImageSuggestionsResponse(BaseModel):
    """Merged image autocomplete list (local tags + Hub, ordered for the UI)."""

    suggestions: list[ImageSuggestion]


class ImageAvailabilityResponse(BaseModel):
    """Result of checking whether a registry image reference can be resolved."""

    ref: str = Field(..., description="Trimmed image reference that was checked.")
    available: bool = Field(
        ...,
        description="True when the image exists locally or the registry reports the manifest.",
    )
    checked: bool = Field(
        default=True,
        description="False for Git clone URLs; the client should not gate deploy on this result.",
    )
    detail: str | None = Field(
        default=None,
        description="Set when ``available`` is false or the check could not complete usefully.",
    )
    error_code: str | None = Field(
        default=None,
        description="Stable machine-readable code when the image is missing (e.g. ``image_not_found``).",
    )
    hints: list[str] | None = Field(
        default=None,
        description="Actionable suggestions when the image cannot be resolved.",
    )
    registry_detail: str | None = Field(
        default=None,
        description="Short message from Docker or the registry when available.",
    )
    can_attempt_deploy: bool = Field(
        default=True,
        description=(
            "When ``available`` is false: false means the reference is missing; true means the "
            "registry denied lookup (401/403) so deploy may still succeed after ``docker login``."
        ),
    )


class RunFromSourceResponse(BaseModel):
    container: ContainerInfo
    kind: Literal["image", "git", "dockerfile_template"]
    image: str
    route_wired: bool = Field(
        default=False,
        description="True if a Traefik route was registered for this deploy.",
    )
    public_url: str | None = Field(
        default=None,
        description="Canonical URL when public_route was used and the route was wired.",
    )
    scaling_policy: ScalingPolicyInfo | None = Field(
        default=None,
        description="Persisted scaling policy when one was requested at deploy time.",
    )
    scaling_policy_warning: str | None = Field(
        default=None,
        description=(
            "Set when deploy succeeded but the requested auto-scaling policy could not be saved."
        ),
    )


class BuilderBuildRequest(BaseModel):
    """POST /api/builder/build body."""

    source: ProjectSource
    tag: str = Field(
        ...,
        min_length=1,
        max_length=256,
        description="Image reference to assign to the built image (e.g. vela/myapp:dev).",
    )
    build_override: BuildOverride | None = Field(
        default=None,
        description="Manual language / build settings when auto-detection is insufficient.",
    )


class BuilderAnalyzeRequest(BaseModel):
    """POST /api/builder/analyze body (local directory on the server)."""

    project_path: str = Field(..., min_length=1, max_length=4096)


class ContainerDeployResponse(BaseModel):
    """Result of POST /containers/deploy with optional edge route metadata."""

    container: ContainerInfo
    route_wired: bool = Field(
        default=False,
        description="True if a Traefik route was registered for this deploy.",
    )
    public_url: str | None = Field(
        default=None,
        description="Canonical URL when public_route was used and the route was wired.",
    )


# ---------------------------------------------------------------------------
# Git source analysis (Gemini pre-fill)
# ---------------------------------------------------------------------------


class AnalyzeGitSourceRequest(BaseModel):
    git_url: str = Field(..., min_length=1, max_length=2048)
    git_branch: str = Field(default="main", max_length=256)
    use_server_default: bool = False


class GitSourceAnalysis(BaseModel):
    git_branch: str | None = None
    container_port: int = Field(default=80, ge=1, le=65535)
    container_name: str | None = None
    env_vars: dict[str, str] = Field(default_factory=dict)
    start_command: list[str] | None = None
    language: str | None = None
    framework: str | None = None
    has_dockerfile: bool = False
    build_strategy: Literal["dockerfile_exists", "generated_dockerfile"] = (
        "generated_dockerfile"
    )
    summary_hint: str = ""
    build_subdir: str | None = None
    needs_manual_build_config: bool = False


class AiPrefillPreferences(BaseModel):
    git_branch: bool = True
    container_port: bool = True
    container_name: bool = True
    env_vars: bool = True
    start_command: bool = True


class AiPrefillPreferencesUpdate(BaseModel):
    git_branch: bool | None = None
    container_port: bool | None = None
    container_name: bool | None = None
    env_vars: bool | None = None
    start_command: bool | None = None


LlmProviderKind = Literal["openai_compatible", "gemini", "anthropic"]


class LlmProviderGet(BaseModel):
    """Stored LLM provider settings; reports key presence, never the key."""
    provider: LlmProviderKind
    base_url: str | None = None
    model: str
    has_key: bool = True


class LlmProviderSet(BaseModel):
    """Request to store LLM provider settings, including a plaintext API key."""
    provider: LlmProviderKind
    base_url: str | None = Field(default=None, max_length=1024, validate_default=True)
    model: str = Field(min_length=1, max_length=255)
    api_key: str | None = Field(default=None, min_length=1, max_length=2048)

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(
        cls, value: str | None, info: ValidationInfo
    ) -> str | None:
        """Require a safe base URL for openai_compatible; clear it for other providers."""
        provider = info.data.get("provider")
        if provider != "openai_compatible":
            return None
        if not value:
            raise ValueError("Base URL is required for OpenAI-compatible providers.")
        root = value.rstrip("/")
        validate_outbound_url(root)
        return root


class LlmProviderTestRequest(BaseModel):
    """Credentials for testing an LLM provider before storing it."""
    provider: LlmProviderKind
    base_url: str | None = Field(default=None, max_length=1024)
    model: str = Field(min_length=1, max_length=255)
    api_key: str = Field(min_length=1, max_length=2048)

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(
        cls, value: str | None, info: ValidationInfo
    ) -> str | None:
        """Require a safe base URL for openai_compatible; clear it for other providers."""
        provider = info.data.get("provider")
        if provider != "openai_compatible":
            return None
        if not value:
            raise ValueError("Base URL is required for OpenAI-compatible providers.")
        root = value.rstrip("/")
        validate_outbound_url(root)
        return root


class LlmProviderTestResponse(BaseModel):
    """Provider test outcome with the reachable model list on success."""
    ok: bool = True
    models: list[str] | None = None


class GeminiConfigStatus(BaseModel):
    configured: bool
    user_provider: LlmProviderGet | None = None


# ---------------------------------------------------------------------------
# Team / projects
# ---------------------------------------------------------------------------


ProjectRoleLiteral = Literal["owner", "operator", "viewer"]
InvitableRoleLiteral = Literal["operator", "viewer"]


class ProjectPublic(BaseModel):
    id: uuid.UUID
    name: str
    is_personal: bool
    role: ProjectRoleLiteral
    owner_email: str
    storage_quota_bytes: int | None = None


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class ProjectMemberPublic(BaseModel):
    user_id: uuid.UUID
    email: str
    role: ProjectRoleLiteral
    created_at: datetime


class ProjectMemberUpdate(BaseModel):
    role: InvitableRoleLiteral


class ProjectInvitationCreate(BaseModel):
    email: EmailStr
    role: InvitableRoleLiteral


class ProjectInvitationPublic(BaseModel):
    id: uuid.UUID
    invitee_user_id: uuid.UUID
    email: str
    role: InvitableRoleLiteral
    created_at: datetime


class IncomingProjectInvitationPublic(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    project_name: str
    inviter_email: str
    role: InvitableRoleLiteral
    created_at: datetime


class MyProjectRolePublic(BaseModel):
    project_id: uuid.UUID
    role: ProjectRoleLiteral


class ProjectStorageQuotaPublic(BaseModel):
    """Team storage quota with usage broken down by container disk and uploads."""
    quota_bytes: int | None
    used_bytes: int
    container_disk_bytes: int
    uploads_bytes: int
    over_quota: bool
    source: str


class ProjectStorageQuotaUpdate(BaseModel):
    """Request to set team quota bytes, or null to fall back to the platform default."""
    storage_quota_bytes: int | None = Field(
        ..., ge=1, description="Bytes, or null to fall back to the platform default."
    )


class ProjectComputeQuotaPublic(BaseModel):
    """Team compute quota, current usage, and the platform ceilings."""

    max_running_containers: int | None
    max_cpu_millicores: int | None
    max_memory_bytes: int | None
    max_deploys_per_hour: int | None
    used_running_containers: int
    used_cpu_millicores: int
    used_memory_bytes: int
    used_deploys_per_hour: int
    platform_ceiling: dict[str, int | None]


class ProjectComputeQuotaUpdate(BaseModel):
    """Request to set one or more team compute quotas."""

    max_running_containers: int | None = Field(default=None, ge=1)
    max_cpu_millicores: int | None = Field(default=None, ge=1)
    max_memory_bytes: int | None = Field(default=None, ge=1)
    max_deploys_per_hour: int | None = Field(default=None, ge=1)


# ---------------------------------------------------------------------------
# Deployment history
# ---------------------------------------------------------------------------


class DeploymentRecordPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    user_id: uuid.UUID
    project_id: uuid.UUID | None = None
    author_email: str
    container_id: str
    container_name: str | None
    source_kind: Literal["image", "git", "dockerfile_template"]
    source_ref: str
    git_branch: str | None
    image_tag: str
    container_port: int
    env_vars: dict[str, str]
    command: list[str] | None
    dockerfile_snapshot: str | None
    build_override: dict | None = None
    public_url: str | None
    created_at: datetime


class DeploymentEnvDiff(BaseModel):
    added: dict[str, str] = Field(default_factory=dict)
    removed: dict[str, str] = Field(default_factory=dict)
    changed: dict[str, dict[str, str]] = Field(
        default_factory=dict,
        description="Keys map to {before, after} env values.",
    )


class DeploymentDiffResponse(BaseModel):
    left_id: uuid.UUID
    right_id: uuid.UUID
    env: DeploymentEnvDiff
    dockerfile_diff: list[str]


class DeploymentUpdateRequest(BaseModel):
    """Mutable deployment config fields.

    Identity/topology fields present in the body are rejected; genuinely
    unknown keys are ignored by the classifier.
    """

    model_config = ConfigDict(extra="allow")

    env_vars: dict[str, str] | None = None
    command: list[str] | None = None
    labels: dict[str, str] | None = None
    health_check: HealthCheckConfig | None = None
    cpu_limit: float | None = None
    memory_limit: int | None = None
    route_host: str | None = None
    route_path_prefix: str | None = None
    route_tls: bool | None = None
    public_route: bool | None = None
    restart_policy: RestartPolicy | None = None


class ConfigFieldDiff(BaseModel):
    before: object | None = None
    after: object | None = None


class DeploymentUpdateDryRunResponse(DeploymentDiffResponse):
    config: dict[str, object]


class RunAcceptedResponse(BaseModel):
    """202 body for async deploy submission; poll GET /api/deploys/active."""

    job_id: str
    status: Literal["in_progress"]


class DeployServiceStatePublic(BaseModel):
    """Per-service runtime state inside a deploy job."""
    model_config = ConfigDict(from_attributes=True)

    name: str
    state: str


class DeployJobPublic(BaseModel):
    """Status snapshot of an async container or stack deploy job."""
    model_config = ConfigDict(from_attributes=True)

    job_id: str
    kind: Literal["container", "stack"]
    project_id: uuid.UUID
    name: str
    source_label: str = ""
    status: Literal["in_progress", "succeeded", "failed"]
    phase: str
    phase_detail: str | None = None
    services: list[DeployServiceStatePublic] = Field(default_factory=list)
    error: dict | None = None
    result: dict | None = None
    created_at: datetime
    finished_at: datetime | None = None


# ---------------------------------------------------------------------------
# Auth schemas
# ---------------------------------------------------------------------------


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=1, max_length=128)


class UserPublic(BaseModel):
    """User shape returned to the client (no password hash)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: EmailStr
    created_at: datetime
    display_name: str | None = None
    pronouns: str | None = None
    avatar_url: str | None = None
    role: UserRole


class AdminUserPublic(BaseModel):
    """User row as shown in the admin user list."""
    id: uuid.UUID
    email: EmailStr
    display_name: str | None = None
    role: UserRole
    is_active: bool
    created_at: datetime


class AdminUserCreate(BaseModel):
    """Request to create a user with email, password, and role."""
    email: EmailStr
    password: str = Field(..., min_length=8, max_length=128)
    display_name: str | None = Field(default=None, max_length=120)
    role: UserRole = UserRole.STUDENT


class AdminUserPatch(BaseModel):
    """Request to change a user's role or active status."""
    role: UserRole | None = None
    is_active: bool | None = None


class AdminUserListResponse(BaseModel):
    """A page of admin-visible users plus the total match count."""
    users: list[AdminUserPublic]
    total: int


class UserProfileUpdate(BaseModel):
    display_name: str | None = Field(default=None, max_length=120)
    pronouns: str | None = Field(default=None, max_length=40)


class TokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    user: UserPublic


class ApiTokenCreate(BaseModel):
    """Request to mint a named API token."""
    name: str = Field(min_length=1, max_length=100)
    scope: Literal["full", "read"] = "full"
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


class ApiTokenPublic(BaseModel):
    """API token metadata without the secret."""
    id: uuid.UUID
    name: str
    prefix: str
    scope: str
    created_at: datetime
    expires_at: datetime | None = None
    last_used_at: datetime | None = None


class ApiTokenCreated(ApiTokenPublic):
    """Token metadata plus the plaintext token, shown exactly once at creation."""
    token: str


class ClerkExchangeRequest(BaseModel):
    clerk_token: str = Field(..., min_length=1, max_length=4096)


class AuthConfigResponse(BaseModel):
    clerk_enabled: bool
    clerk_publishable_key: str | None = None
    clerk_frontend_api: str | None = None


# ---------------------------------------------------------------------------
# GitHub OAuth schemas
# ---------------------------------------------------------------------------


class GitHubAuthorizeUrlResponse(BaseModel):
    authorize_url: str = Field(
        ..., description="GitHub authorize URL the SPA navigates to."
    )


class GitHubStatusResponse(BaseModel):
    connected: bool
    login: str | None = None
    avatar_url: str | None = None
    scopes: list[str] = Field(default_factory=list)
    connected_at: datetime | None = None


class GitHubRepoSummary(BaseModel):
    full_name: str
    default_branch: str
    private: bool
    html_url: str
    description: str | None = None


class GitHubBranchSummary(BaseModel):
    name: str


# ---------------------------------------------------------------------------
# User library (Dockerfile templates)
# ---------------------------------------------------------------------------


class DockerfileTemplateCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    contents: str = Field(..., min_length=1)


class DockerfileTemplateUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    contents: str | None = Field(default=None, min_length=1)


class DockerfileTemplatePublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    contents: str
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# Email notifications
# ---------------------------------------------------------------------------


class EmailNotificationPreferences(BaseModel):
    """Get/set user email notification preferences."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID | None = None
    user_id: uuid.UUID
    email: EmailStr
    alerts_enabled: bool
    alert_types: list[Literal["stop", "failure", "unhealthy", "storage"]] = Field(
        default=["stop", "failure", "unhealthy", "storage"]
    )
    alert_frequency: Literal["immediate", "daily_digest", "weekly_summary"] = Field(
        default="immediate"
    )
    created_at: datetime
    updated_at: datetime


class EmailNotificationPreferencesUpdate(BaseModel):
    """Update email notification preferences."""

    email: EmailStr | None = None
    alerts_enabled: bool | None = None
    alert_types: list[Literal["stop", "failure", "unhealthy", "storage"]] | None = None
    alert_frequency: Literal["immediate", "daily_digest", "weekly_summary"] | None = (
        None
    )


class AlertHistoryEntry(BaseModel):
    """Alert sent to user."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    container_id: str
    event_type: str
    sent_at: datetime
    email_sent_to: str | None
    status: Literal["sent", "failed"]


# ---------------------------------------------------------------------------
# Container Monitoring
# ---------------------------------------------------------------------------


class ContainerMonitoringStatus(BaseModel):
    """Status of container monitoring system."""

    enabled: bool
    interval_seconds: int
    total_containers_tracked: int


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------


class AuditLogEntry(BaseModel):
    """One audit log entry, validated from the AuditLog ORM row."""
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    user_id: uuid.UUID
    action: str
    target_type: str
    target_id: str
    details: dict | None = None
    created_at: datetime


class AuditLogListResponse(BaseModel):
    """A page of audit entries plus the total match count."""
    entries: list[AuditLogEntry]
    total: int


# Stacks
# ---------------------------------------------------------------------------


class StackServiceCreate(BaseModel):
    service_name: str = Field(min_length=1, max_length=128)
    source_kind: Literal["image", "git", "dockerfile_template"]
    source_ref: str = Field(min_length=1, max_length=2048)
    git_branch: str | None = Field(default=None, max_length=256)
    container_port: int = Field(default=80, ge=1, le=65535)
    env_vars: dict[str, str] = Field(default_factory=dict)
    command: list[str] | None = None
    public_route: bool = False
    depends_on: list[str] | None = None
    volumes: list[VolumeMountRequest] = Field(default_factory=list)
    scaling_policy: ScalingPolicyConfig | None = None
    build_override: BuildOverride | None = None
    detected: bool = False


class StackCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    project_id: uuid.UUID | None = None
    services: list[StackServiceCreate] = Field(min_length=1)
    child_stack_ids: list[uuid.UUID] = Field(default_factory=list)


class StackServicePublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    stack_id: uuid.UUID
    service_name: str
    source_kind: str
    source_ref: str
    git_branch: str | None = None
    container_port: int
    env_vars: dict[str, str]
    command: list[str] | None
    public_route: bool
    depends_on: list[str] | None
    volumes: list
    scaling_policy: dict | None
    build_override: dict | None = None


class StackPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID
    name: str
    network_name: str
    created_at: datetime
    services: list[StackServicePublic] = []
    child_stack_ids: list[uuid.UUID] = []


class ManifestParseRequest(BaseModel):
    """Raw compose or k8s YAML to parse into stack services."""
    yaml_content: str


class ManifestParseResponse(BaseModel):
    """Services parsed from a manifest with warnings and its detected kind."""
    services: list[StackServiceCreate]
    warnings: list[str] = []
    manifest_kind: Literal["compose", "k8s"]


class AnalyzeRepoRequest(BaseModel):
    """Request to analyze a git repository into stack services."""
    git_url: str = Field(min_length=1, max_length=2048)
    git_branch: str = Field(default="main", max_length=256)
    use_server_default: bool = False


class AnalyzeRepoResponse(BaseModel):
    """Services detected in a repository plus manifest info and warnings."""
    services: list[StackServiceCreate]
    warnings: list[str] = []
    manifest_kind: Literal["compose", "k8s", "llm"]
    manifest_path: str | None = None
    summary_hint: str | None = None



# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


class MetricPoint(BaseModel):
    """Single stored metric row returned to the client."""

    timestamp: datetime
    cpu_percent: float
    memory_usage_bytes: int
    memory_limit_bytes: int
    memory_percent: float
    network_rx_bytes: int
    network_tx_bytes: int


class MetricSummary(BaseModel):
    """Aggregated stats for a time bucket."""

    bucket_start: datetime
    cpu_avg: float
    cpu_max: float
    cpu_min: float
    memory_usage_avg: int
    memory_usage_max: int
    memory_limit_avg: int
    memory_percent_avg: float
    memory_percent_max: float
    network_rx_total: int
    network_tx_total: int


class ContainerUsageEntry(BaseModel):
    """One container's latest stored usage snapshot (None usage = not running)."""

    container_id: str
    name: str
    status: str
    project_id: uuid.UUID | None
    project_name: str | None
    team_name: str | None
    cpu_percent: float | None
    memory_usage_bytes: int | None
    memory_percent: float | None


class ProjectUsage(BaseModel):
    """Latest usage across one project's containers (team or personal)."""

    project_id: uuid.UUID | None
    project_name: str | None
    team_name: str | None
    cpu_percent_total: float
    memory_usage_bytes_total: int
    storage_quota_bytes: int | None = None
    storage_used_bytes: int = 0
    storage_over_quota: bool = False
    containers: list[ContainerUsageEntry]


class UsageSummary(BaseModel):
    """Latest resource usage for every container the caller can access."""

    projects: list[ProjectUsage]
    total_cpu_percent: float
    total_memory_usage_bytes: int
    running_containers: int


class TeamShowback(BaseModel):
    team_name: str
    cpu_seconds: float
    memory_gib_hours: float
    storage_gib_days: float
    cost_currency: None = None


class ShowbackSummary(BaseModel):
    month: str
    teams: list[TeamShowback]


# ---------------------------------------------------------------------------
# Secrets (write-only values)
# ---------------------------------------------------------------------------


class SecretPublic(BaseModel):
    id: uuid.UUID
    name: str
    project_id: uuid.UUID | None
    has_value: bool
    latest_version: int
    created_at: datetime


class SecretCreate(BaseModel):
    name: str = Field(
        ..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$"
    )
    value: str = Field(..., min_length=1)
    project_id: uuid.UUID | None = None


class SecretValueUpdate(BaseModel):
    value: str = Field(..., min_length=1)


# ---------------------------------------------------------------------------
# GitHub App and webhooks (secrets are write-only; responses are metadata only)
# ---------------------------------------------------------------------------


class GitHubAppConfigSet(BaseModel):
    app_id: str = Field(..., min_length=1, max_length=64)
    slug: str | None = Field(default=None, max_length=128)
    private_key: str = Field(..., min_length=1)
    webhook_secret: str = Field(..., min_length=1)


class GitHubAppConfigGet(BaseModel):
    configured: bool
    app_id: str | None
    slug: str | None
    has_private_key: bool
    has_webhook_secret: bool
    connected_at: datetime | None


class GitHubAppInstallationLinkSet(BaseModel):
    installation_id: str = Field(..., min_length=1, max_length=64)
    account_login: str | None = Field(default=None, max_length=128)


class GitHubAppInstallationLinkGet(BaseModel):
    project_id: uuid.UUID
    installation_id: str
    account_login: str | None


class GitHubWebhookConfigSet(BaseModel):
    repo_full_name: str = Field(..., min_length=1, max_length=256)
    enabled: bool = False
    branch_filters: list[str] = Field(default_factory=list)
    preview_enabled: bool = False
    preview_ttl_seconds: int = Field(default=3600, ge=60)
    installation_id: str | None = Field(default=None, max_length=64)
    account_login: str | None = Field(default=None, max_length=128)


class GitHubWebhookConfigGet(BaseModel):
    project_id: uuid.UUID
    repo_full_name: str | None
    enabled: bool
    branch_filters: list[str]
    preview_enabled: bool
    preview_ttl_seconds: int
    installation_id: str | None = None
    account_login: str | None = None


class GitHubWebhookDeliveryEntry(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    delivery_id: str
    repo_full_name: str | None
    event: str
    action: str | None
    branch: str | None
    pr_number: int | None
    is_fork: bool
    status: str
    received_at: datetime
    error: str | None


class PreviewPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    repo_full_name: str
    pr_number: int
    head_sha: str
    public_url: str | None
    route_host: str | None
    expires_at: datetime
    status: str
    closed_at: datetime | None
