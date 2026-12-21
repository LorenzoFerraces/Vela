"""GitHub webhook routing policy and settings claim validation."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import WebhookRouteConflictError
from app.db.models import (
    GitHubAppInstall,
    GitHubAppInstallationId,
    GitHubWebhookConfig,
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
