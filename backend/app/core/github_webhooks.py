"""GitHub webhook routing policy and settings claim validation."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from app.core.auth.enums import UserRole
from app.core.exceptions import (
    GitHubAppNotConfiguredError,
    WebhookRepoNotVerifiableError,
    WebhookRouteConflictError,
    WebhookVerificationUnavailableError,
)
from app.core.github_app import installation_token
from app.core.oauth import decrypt_identity_token, get_github_identity
from app.db.models import (
    GitHubAppInstall,
    GitHubAppInstallationId,
    GitHubWebhookConfig,
    User,
)

logger = logging.getLogger(__name__)

_VERIFY_UNAVAILABLE_MESSAGE = (
    "GitHub could not verify this repository claim right now. Retry shortly."
)


@dataclass(frozen=True)
class ResolvedWebhook:
    """A uniquely matched project webhook config and routing installation."""

    config: GitHubWebhookConfig
    installation_id: str | None = None


def normalize_repo_full_name(value: str) -> str:
    """Canonical repository name used for writes and case-insensitive matching."""
    return value.strip().lower()


def normalized_repo_expression(
    column: ColumnElement[str] | InstrumentedAttribute[str],
) -> ColumnElement[str]:
    """SQL comparison expression matching stored repo names case-insensitively."""
    return func.lower(func.trim(column))


def _installation_id_from_payload(body: dict[str, Any]) -> tuple[bool, str | None]:
    """Return whether an installation object was supplied and its normalized ID."""
    if "installation" not in body or body["installation"] is None:
        return False, None
    installation = body["installation"]
    if not isinstance(installation, dict):
        return True, None
    raw_id = installation.get("id")
    if isinstance(raw_id, bool):
        return True, None
    if isinstance(raw_id, int):
        return True, str(raw_id) if raw_id > 0 else None
    if isinstance(raw_id, str):
        stripped = raw_id.strip()
        if stripped.isdigit() and int(stripped) > 0:
            return True, stripped
    return True, None


async def resolve_webhook_config(
    session: AsyncSession, install: GitHubAppInstall, body: dict[str, Any]
) -> ResolvedWebhook | None:
    """Resolve an enabled project config from a signed App-level delivery."""
    repository = body.get("repository")
    repo_value = repository.get("full_name") if isinstance(repository, dict) else None
    repo_full_name = (
        normalize_repo_full_name(repo_value) if isinstance(repo_value, str) else ""
    )
    if repo_full_name == "":
        logger.info("Ignoring GitHub delivery with no repository full name")
        return None

    supplied_installation, installation_id = _installation_id_from_payload(body)
    if not supplied_installation:
        # ponytail: legacy payloads without an installation object resolve by
        # unique repo, but only through a mapping for the current App.
        legacy_rows = (
            await session.execute(
                select(GitHubWebhookConfig)
                .join(
                    GitHubAppInstallationId,
                    GitHubAppInstallationId.project_id
                    == GitHubWebhookConfig.project_id,
                )
                .where(
                    GitHubAppInstallationId.app_install_id == install.id,
                    normalized_repo_expression(GitHubWebhookConfig.repo_full_name)
                    == repo_full_name,
                    GitHubWebhookConfig.enabled.is_(True),
                )
            )
        ).scalars().all()
        if len(legacy_rows) == 1:
            return ResolvedWebhook(config=legacy_rows[0])
        logger.info(
            "Ignoring legacy GitHub delivery for repo %s: %d matching configs",
            repo_full_name,
            len(legacy_rows),
        )
        return None
    if installation_id is None:
        logger.info(
            "Ignoring GitHub delivery with invalid installation object for repo %s",
            repo_full_name,
        )
        return None

    matches = (
        await session.execute(
            select(GitHubWebhookConfig)
            .join(
                GitHubAppInstallationId,
                GitHubAppInstallationId.project_id
                == GitHubWebhookConfig.project_id,
            )
            .where(
                GitHubAppInstallationId.app_install_id == install.id,
                GitHubAppInstallationId.installation_id == installation_id,
                normalized_repo_expression(GitHubWebhookConfig.repo_full_name)
                == repo_full_name,
                GitHubWebhookConfig.enabled.is_(True),
            )
        )
    ).scalars().all()
    if len(matches) == 1:
        return ResolvedWebhook(config=matches[0], installation_id=installation_id)
    logger.info(
        "Ignoring GitHub delivery for installation %s repo %s: %d matching configs",
        installation_id,
        repo_full_name,
        len(matches),
    )
    return None


async def ensure_webhook_claim_available(
    session: AsyncSession,
    *,
    app_install_id: uuid.UUID,
    project_id: uuid.UUID,
    repo_full_name: str,
    installation_id: str,
) -> None:
    """Reject a competing project claiming the same installation/repo route."""
    competitor = (
        await session.execute(
            select(GitHubWebhookConfig.project_id)
            .join(
                GitHubAppInstallationId,
                GitHubAppInstallationId.project_id
                == GitHubWebhookConfig.project_id,
            )
            .where(
                GitHubWebhookConfig.project_id != project_id,
                normalized_repo_expression(GitHubWebhookConfig.repo_full_name)
                == normalize_repo_full_name(repo_full_name),
                GitHubWebhookConfig.enabled.is_(True),
                GitHubAppInstallationId.app_install_id == app_install_id,
                GitHubAppInstallationId.installation_id == installation_id,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if competitor is not None:
        raise WebhookRouteConflictError(
            "This repository is already routed for another project "
            "under that GitHub installation."
        )


def _rate_limit_signaled(response: httpx.Response) -> bool:
    """Detect GitHub rate-limit/abuse 403 responses and 429 responses."""
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    if response.headers.get("retry-after"):
        return True
    if response.headers.get("x-ratelimit-remaining", "").strip() == "0":
        return True
    try:
        message = str(response.json().get("message", ""))
    except (ValueError, AttributeError):
        message = response.text
    lowered = message.lower()
    return "rate limit" in lowered or "abuse detection" in lowered


def _claim_error_for_response(
    response: httpx.Response, message: str
) -> WebhookRepoNotVerifiableError | WebhookVerificationUnavailableError | None:
    """Classify a GitHub verification response: only HTTP 200 permits the claim."""
    if response.status_code == 200:
        return None
    if _rate_limit_signaled(response) or response.status_code >= 500:
        return WebhookVerificationUnavailableError(_VERIFY_UNAVAILABLE_MESSAGE)
    if 400 <= response.status_code < 500:
        return WebhookRepoNotVerifiableError(message)
    return WebhookVerificationUnavailableError(_VERIFY_UNAVAILABLE_MESSAGE)


def _installation_claim_message(installation_id: str, repo_full_name: str) -> str:
    return (
        f"GitHub did not confirm that installation {installation_id} serves "
        f"{repo_full_name}. Check the GitHub App credentials and the "
        "installation's repository access."
    )


def _claimer_claim_message(repo_full_name: str) -> str:
    return (
        f"Your GitHub account cannot access {repo_full_name}. "
        "Connect a GitHub account with repository access."
    )


async def _github_repo_response(
    access_token: str, repo_full_name: str
) -> httpx.Response:
    """GET /repos/{full_name}, mapping network failures to unavailable."""
    try:
        async with httpx.AsyncClient() as client:
            return await client.get(
                f"https://api.github.com/repos/{repo_full_name}",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
    except httpx.HTTPError as exc:
        logger.warning("Could not reach GitHub while verifying %s", repo_full_name)
        raise WebhookVerificationUnavailableError(
            _VERIFY_UNAVAILABLE_MESSAGE
        ) from exc


async def _verify_github_repo_access(
    access_token: str, repo_full_name: str, *, message: str
) -> None:
    response = await _github_repo_response(access_token, repo_full_name)
    error = _claim_error_for_response(response, message)
    if error is not None:
        raise error


async def verify_webhook_repo_claim(
    session: AsyncSession,
    *,
    user: User,
    project_id: uuid.UUID,
    installation_id: str,
    repo_full_name: str,
) -> None:
    """Reject a claim GitHub cannot confirm or cannot verify right now.

    The App installation token proves the pair actually serves deliveries;
    the claimer's own GitHub credential proves they may point them at it.
    Admins skip only the claimer identity/access check, never installation
    verification. Definitive failures raise WebhookRepoNotVerifiableError
    (403); transient failures raise WebhookVerificationUnavailableError (503)
    so the caller can retry without treating the claim as denied.
    """
    repo_full_name = normalize_repo_full_name(repo_full_name)
    installation_message = _installation_claim_message(
        installation_id, repo_full_name
    )
    try:
        token = await installation_token(
            session, project_id, installation_id=installation_id
        )
    except GitHubAppNotConfiguredError as exc:
        raise WebhookRepoNotVerifiableError(installation_message) from exc
    except httpx.HTTPStatusError as exc:
        error = _claim_error_for_response(exc.response, installation_message)
        if error is None:
            error = WebhookVerificationUnavailableError(
                _VERIFY_UNAVAILABLE_MESSAGE
            )
        raise error from exc
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        logger.warning(
            "Could not mint an installation token while verifying %s for project %s",
            repo_full_name,
            project_id,
        )
        raise WebhookVerificationUnavailableError(
            _VERIFY_UNAVAILABLE_MESSAGE
        ) from exc

    await _verify_github_repo_access(
        token, repo_full_name, message=installation_message
    )
    if user.role == UserRole.ADMIN:
        return

    identity = await get_github_identity(session, user.id)
    claimer_token = decrypt_identity_token(identity) if identity is not None else None
    if claimer_token is None:
        raise WebhookRepoNotVerifiableError(
            "Connect your GitHub account with access to this repository "
            "before claiming it."
        )
    await _verify_github_repo_access(
        claimer_token,
        repo_full_name,
        message=_claimer_claim_message(repo_full_name),
    )
