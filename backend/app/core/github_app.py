"""GitHub App signature verification and installation access tokens."""

from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from datetime import datetime

import httpx
import jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import GitHubAppNotConfiguredError
from app.core.security.secrets import decrypt_secret
from app.db.models import GitHubAppInstall, GitHubAppInstallationId

_TOKEN_CACHE: dict[str, tuple[str, float]] = {}


def _clear_token_cache() -> None:
    """Drop cached installation tokens (tests and credential rotation)."""
    _TOKEN_CACHE.clear()


def verify_installation_target(
    target_type: str | None, target_id: str | None, app_id: str
) -> bool:
    """Reject App-level deliveries aimed at a different GitHub App.

    Missing headers are tolerated: they are not a mismatch, and older
    deliveries do not send them.
    """
    if target_type is None and target_id is None:
        return True
    return target_type == "integration" and target_id == app_id


def verify_github_signature(
    payload: bytes, secret: str, signature: str | None
) -> bool:
    """Constant-time check of GitHub's ``X-Hub-Signature-256`` header."""
    if signature is None or not signature.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    # Compare bytes: non-ASCII header values are valid latin-1 str but raise
    # TypeError in the str form of compare_digest (unauthenticated 500).
    return hmac.compare_digest(
        signature.removeprefix("sha256=").encode("utf-8"), expected.encode("utf-8")
    )


async def installation_token(session: AsyncSession, project_id: uuid.UUID) -> str:
    """Mint an App JWT and exchange it for a project's installation token."""
    install = (await session.execute(select(GitHubAppInstall))).scalar_one_or_none()
    if install is None:
        raise GitHubAppNotConfiguredError("GitHub App is not configured")
    mapping = (
        await session.execute(
            select(GitHubAppInstallationId).where(
                GitHubAppInstallationId.project_id == project_id
            )
        )
    ).scalar_one_or_none()
    if mapping is None:
        raise GitHubAppNotConfiguredError(
            "No GitHub App installation is linked to this project"
        )
    cached = _TOKEN_CACHE.get(mapping.installation_id)
    if cached is not None and cached[1] - 30 > time.time():
        return cached[0]

    now = int(time.time())
    assertion = jwt.encode(
        {"iat": now - 60, "exp": now + 540, "iss": install.app_id},
        decrypt_secret(install.private_key_encrypted),
        algorithm="RS256",
    )
    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"https://api.github.com/app/installations/{mapping.installation_id}/access_tokens",
            headers={
                "Authorization": f"Bearer {assertion}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        response.raise_for_status()
        payload = response.json()
    token = str(payload["token"])
    expires_at = time.time() + 3600
    raw_expiry = payload.get("expires_at")
    if isinstance(raw_expiry, str):
        try:
            expires_at = datetime.fromisoformat(raw_expiry).timestamp()
        except ValueError:
            pass
    # ponytail: per-process dict, no lock; duplicate mints under a burst are harmless.
    _TOKEN_CACHE[mapping.installation_id] = (token, expires_at)
    return token
