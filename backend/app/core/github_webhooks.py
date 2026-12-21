"""GitHub webhook routing policy and settings claim validation."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth.enums import UserRole
from app.core.exceptions import (
    WebhookRepoNotVerifiableError,
    WebhookRouteConflictError,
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


@dataclass(frozen=True)
class ResolvedWebhook:
    """A uniquely matched project webhook config and routing installation."""

    config: GitHubWebhookConfig
    installation_id: str | None = None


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
    repo_full_name = repo_value.strip() if isinstance(repo_value, str) else ""
    if repo_full_name == "":
        logger.info("Ignoring GitHub delivery with no repository full name")
        return None

    supplied_installation, installation_id = _installation_id_from_payload(body)
    if not supplied_installation:
        # ponytail: legacy payloads without an installation object resolve by unique repo.
        legacy_rows = (
            await session.execute(
                select(GitHubWebhookConfig).where(
                    GitHubWebhookConfig.repo_full_name == repo_full_name,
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
                GitHubWebhookConfig.repo_full_name == repo_full_name,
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
                GitHubWebhookConfig.repo_full_name == repo_full_name,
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


async def _github_repo_status(access_token: str, repo_full_name: str) -> int | None:
    """GET /repos/{full_name}; ``None`` when GitHub could not be reached."""
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(
                f"https://api.github.com/repos/{repo_full_name}",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
    except httpx.HTTPError:
        logger.warning("Could not reach GitHub while verifying %s", repo_full_name)
        return None
    return response.status_code


async def verify_webhook_repo_claim(
    session: AsyncSession,
    *,
    user: User,
    project_id: uuid.UUID,
    installation_id: str,
    repo_full_name: str,
) -> None:
    """Reject a claim GitHub cannot confirm for the installation or the claimer.

    The App installation token proves the pair actually serves deliveries;
    the claimer's own GitHub credential proves they may point them at it.
    Unreachable GitHub or an unmintable token skips the checks it gates —
    only definitive GitHub answers (or a missing claimer credential) reject.
    """
    token: str | None = None
    try:
        token = await installation_token(
            session, project_id, installation_id=installation_id, force_refresh=True
        )
    except Exception:  # noqa: BLE001 — an unmintable token skips the pair check; the claimer check below still applies
        logger.warning(
            "Could not mint an installation token while verifying %s for project %s",
            repo_full_name,
            project_id,
        )
    if token is not None:
        status = await _github_repo_status(token, repo_full_name)
        if status in (403, 404):
            raise WebhookRepoNotVerifiableError(
                f"GitHub does not confirm that installation {installation_id} "
                f"serves {repo_full_name}."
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
    status = await _github_repo_status(claimer_token, repo_full_name)
    if status is not None and status != 200:
        raise WebhookRepoNotVerifiableError(
            f"Your GitHub account cannot access {repo_full_name}."
        )
