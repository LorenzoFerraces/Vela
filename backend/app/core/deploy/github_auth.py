"""GitHub HTTPS auth helpers for git-source deploys (token lookup, failure heuristics)."""

from __future__ import annotations

import uuid
from urllib.parse import urlparse

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import GitHubAppNotConfiguredError
from app.core.github_app import installation_token
from app.core.oauth import decrypt_identity_token, get_github_identity
from app.db.models import User


def is_github_https_url(source: str) -> bool:
    """True for the HTTPS forms we can authenticate with a stored access token."""
    try:
        parsed = urlparse(source)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return host == "github.com" or host.endswith(".github.com")


async def github_token_for_url(
    session: AsyncSession, user: User, source: str
) -> str | None:
    """Decrypt the user's GitHub token if ``source`` is a GitHub HTTPS URL."""
    if not is_github_https_url(source):
        return None
    identity = await get_github_identity(session, user.id)
    if identity is None:
        return None
    return decrypt_identity_token(identity)


async def github_token_for_project(
    session: AsyncSession, project_id: uuid.UUID, user: User
) -> str | None:
    """Prefer the project's App installation token, fall back to the user's PAT."""
    try:
        # Manual deploys are human-paced: always mint fresh so a revoked
        # cached token cannot fail checkout until the cache expires.
        return await installation_token(session, project_id, force_refresh=True)
    except GitHubAppNotConfiguredError:
        return await github_token_for_url(session, user, "https://github.com/")


def looks_like_auth_failure(error_message: str) -> bool:
    """Heuristically decide a git error message is an auth failure."""
    lowered = error_message.lower()
    auth_markers = (
        "authentication failed",
        "could not read username",
        "terminal prompts disabled",
        "http 401",
        "http 403",
        "403",
        "401",
        "permission denied",
        "repository not found",
    )
    return any(marker in lowered for marker in auth_markers)
