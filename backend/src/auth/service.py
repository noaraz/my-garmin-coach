from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from fastapi import HTTPException
from sqlalchemy import delete, update
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from src.auth.jwt import create_access_token, hash_token
from src.auth.models import InviteCode, RefreshToken, User
from src.auth.schemas import (
    BootstrapRequest,
    BootstrapResponse,
    GoogleAuthRequest,
    ResetAdminsRequest,
    ResetAdminsResponse,
)
from src.core import cache
from src.core.config import get_settings

logger = logging.getLogger(__name__)

# A rotated refresh token reused within this window is a benign race (two tabs,
# or a proxy replay), not theft. Must exceed the Cloudflare Worker's 30s write
# timeout (LONG_RUNNING_TIMEOUT_MS in deploy/cloudflare-worker/worker.mjs) so a
# retry after a 504 still lands inside it.
REFRESH_REUSE_GRACE_SECONDS = 60

_GOOGLE_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
_GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"


async def _google_userinfo(access_token: str) -> dict[str, Any]:
    """Fetch and validate user info from Google using an OAuth2 access token.

    Uses the tokeninfo endpoint to validate the token audience (azp claim),
    then the userinfo endpoint for the full profile (sub, email, picture, etc.).
    Token is sent in the POST body — not as a URL query param — to avoid
    leaking it into server access logs.
    """
    settings = get_settings()
    try:
        async with httpx.AsyncClient() as client:
            # Validate token audience via tokeninfo — azp is the OAuth2 client_id
            # that issued the token. The userinfo endpoint does not expose this claim.
            # POST body avoids exposing the token in server access logs.
            if settings.google_client_id:
                ti_resp = await client.post(
                    _GOOGLE_TOKENINFO_URL,
                    data={"access_token": access_token},
                )
                if ti_resp.status_code != 200:
                    raise HTTPException(status_code=401, detail="Invalid Google access token")
                ti = ti_resp.json()
                if ti.get("azp") != settings.google_client_id:
                    raise HTTPException(status_code=401, detail="Google token audience mismatch")

            resp = await client.get(
                _GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
    except HTTPException:
        raise
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Google service unavailable")
    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Invalid Google access token")
    data = resp.json()
    if not data.get("email_verified"):
        raise HTTPException(status_code=401, detail="Google account email is not verified")
    return data


async def bootstrap(
    request: BootstrapRequest,
    session: AsyncSession,
) -> BootstrapResponse:
    """Create the first admin user via Google OAuth and generate 5 invite codes.

    Raises:
        HTTPException 403 if setup_token is wrong.
        HTTPException 409 if any user already exists.
        HTTPException 401 if the Google access token is invalid.
    """
    settings = get_settings()
    if not secrets.compare_digest(request.setup_token, settings.bootstrap_secret):
        raise HTTPException(status_code=403, detail="Invalid setup token")

    existing = (await session.exec(select(User).limit(1))).first()
    if existing is not None:
        raise HTTPException(status_code=409, detail="Admin already exists")

    userinfo = await _google_userinfo(request.google_access_token)
    admin = User(
        email=userinfo["email"],
        google_oauth_sub=userinfo["sub"],
        is_admin=True,
    )
    session.add(admin)
    await session.commit()
    await session.refresh(admin)

    # Batch create 5 invite codes (inline to avoid per-invite commit overhead)
    codes: list[str] = []
    for _ in range(5):
        code = secrets.token_urlsafe(16)
        invite = InviteCode(code=code, created_by=admin.id)
        session.add(invite)
        codes.append(code)
    await session.commit()

    return BootstrapResponse(invite_codes=codes)


async def google_auth(
    request: GoogleAuthRequest,
    session: AsyncSession,
) -> tuple[str, str]:
    """Authenticate or register a user via Google OAuth.

    Returns tuple of (access_token, raw_refresh_token).

    Raises:
        HTTPException 401 if the Google access token is invalid.
        HTTPException 403 if user is unknown and no valid invite code provided.
    """
    userinfo = await _google_userinfo(request.access_token)
    google_sub: str = userinfo["sub"]
    email: str = userinfo["email"]

    # Find existing user by google_oauth_sub only — never fall back to email,
    # as that would allow any Google account with a matching email to take over
    # an existing account.
    user = (
        await session.exec(
            select(User).where(User.google_oauth_sub == google_sub)
        )
    ).first()

    # Existing user -> issue tokens
    if user:
        access_token = create_access_token(user.id, user.email, user.is_admin)
        raw_refresh_token = await create_refresh_token_record(user.id, session)
        return (access_token, raw_refresh_token)

    # New user with invite -> create account
    if request.invite_code:
        invite = (
            await session.exec(
                select(InviteCode).where(InviteCode.code == request.invite_code)
            )
        ).first()
        if invite is None or invite.used_by is not None:
            raise HTTPException(
                status_code=403, detail="Invalid or already-used invite code"
            )

        user = User(
            email=email,
            google_oauth_sub=google_sub,
        )
        session.add(user)
        await session.flush()  # Get user.id without committing

        invite.used_by = user.id
        invite.used_at = datetime.now(timezone.utc).replace(tzinfo=None)
        session.add(invite)

        access_token = create_access_token(user.id, user.email, user.is_admin)
        raw_refresh_token = await create_refresh_token_record(user.id, session)
        return (access_token, raw_refresh_token)

    # No invite -> 403
    raise HTTPException(
        status_code=403, detail="No account found. Request an invite to join."
    )


async def reset_admins(
    request: ResetAdminsRequest,
    session: AsyncSession,
) -> ResetAdminsResponse:
    """Delete all users and invite codes (full factory reset).

    Raises:
        HTTPException 403 if setup_token is wrong.
    """
    settings = get_settings()
    if not secrets.compare_digest(request.setup_token, settings.bootstrap_secret):
        raise HTTPException(status_code=403, detail="Invalid setup token")

    # Count users before deletion (for response)
    users = (await session.exec(select(User))).all()
    user_count = len(users)

    # Bulk delete — FK order: RefreshToken, InviteCode, then User
    await session.execute(delete(RefreshToken))
    await session.execute(delete(InviteCode))
    await session.execute(delete(User))
    await session.commit()

    # Invalidate all cached user entries (users are now deleted)
    cache.clear()

    return ResetAdminsResponse(deleted=user_count)


async def refresh_token(
    refresh_tok: str,
    session: AsyncSession,
) -> tuple[str, str]:
    """Exchange an opaque refresh token for a new access token + rotated refresh token.

    Returns tuple of (access_token, new_raw_refresh_token).

    Raises:
        HTTPException 401 on invalid, expired, or revoked refresh token.
    """
    token_hash = hash_token(refresh_tok)
    record = (
        await session.exec(
            select(RefreshToken).where(RefreshToken.token_hash == token_hash)
        )
    ).first()

    # Case 1: Hash not found
    if record is None:
        raise HTTPException(status_code=401, detail="Invalid refresh token")

    # Case 2a: Rotated moments ago — a benign race (a proxy or client retrying
    # after a timeout; tabs coordinate via a Web Lock in the frontend). Issue a
    # fresh token instead of treating it as theft, but only while the token that
    # replaced it is still live (logout, logout-all and theft revoke-all revoke
    # the successor and so close the window), and only ONCE per rotated token:
    # a second reuse falls through to theft detection, so a copied token cannot
    # mint unlimited sessions inside the window. Logged-out tokens have no
    # replaced_at and never qualify. Expiry is not re-checked here: rotation
    # only happens on unexpired tokens, so a token in its grace window is at
    # most 60s past expiry.
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if (
        record.revoked
        and record.replaced_at is not None
        and now - record.replaced_at <= timedelta(seconds=REFRESH_REUSE_GRACE_SECONDS)
        and await _successor_is_live(record, session)
        and await _claim_grace_use(record, now, session)
    ):
        user = await session.get(User, record.user_id)
        if user is None or not user.is_active:
            raise HTTPException(status_code=401, detail="User not found or inactive")
        logger.warning(
            f"Rotated refresh token reused within grace window for user_id={record.user_id}"
        )
        new_raw_token = await create_refresh_token_record(user.id, session)
        access_token = create_access_token(user.id, user.email, user.is_admin)
        return (access_token, new_raw_token)

    # Case 2b: Hash found but revoked (theft detection)
    if record.revoked:
        logger.warning(
            f"Revoked token used for user_id={record.user_id} — revoking all tokens (theft)"
        )
        await revoke_all_refresh_tokens(record.user_id, session)
        await session.commit()  # persist revocations before raising
        raise HTTPException(status_code=401, detail="Invalid refresh token")

    # Case 3: Expired
    if record.expires_at < now:
        raise HTTPException(status_code=401, detail="Refresh token expired")

    # Valid token — rotate
    user = await session.get(User, record.user_id)
    if user is None or not user.is_active:
        raise HTTPException(status_code=401, detail="User not found or inactive")

    new_raw_token = await rotate_refresh_token(record, user.id, session)
    access_token = create_access_token(user.id, user.email, user.is_admin)
    return (access_token, new_raw_token)


async def create_invite(
    created_by_user: User,
    session: AsyncSession,
) -> InviteCode:
    """Create a new invite code for the current user."""
    code = secrets.token_urlsafe(16)
    invite = InviteCode(code=code, created_by=created_by_user.id)
    session.add(invite)
    await session.commit()
    await session.refresh(invite)
    return invite


async def create_refresh_token_record(
    user_id: int,
    session: AsyncSession,
) -> str:
    """Create a new opaque RefreshToken in the DB.

    Returns the raw token string (caller must send in httpOnly cookie).
    Does NOT commit — caller commits once.
    """
    raw_token, _ = await _new_refresh_token(user_id, session)
    return raw_token


async def _new_refresh_token(
    user_id: int,
    session: AsyncSession,
) -> tuple[str, RefreshToken]:
    """Add a new RefreshToken and flush so its id is available. Does NOT commit."""
    raw_token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=7)
    record = RefreshToken(
        token_hash=hash_token(raw_token),
        user_id=user_id,
        expires_at=expires_at,
    )
    session.add(record)
    await session.flush()
    return raw_token, record


async def rotate_refresh_token(
    old_record: RefreshToken,
    user_id: int,
    session: AsyncSession,
) -> str:
    """Mark old token as revoked, create new token.

    Returns the raw new token string.
    Does NOT commit — caller commits once.
    """
    raw_token, new_record = await _new_refresh_token(user_id, session)

    # Revoke old token (record already loaded by caller — no second DB fetch)
    old_record.revoked = True
    old_record.replaced_at = datetime.now(timezone.utc).replace(tzinfo=None)
    old_record.replaced_by_id = new_record.id
    session.add(old_record)
    return raw_token


async def _claim_grace_use(
    record: RefreshToken, now: datetime, session: AsyncSession
) -> bool:
    """Atomically mark the grace window used. False if it was already used.

    A conditional UPDATE (not read-then-write) so two concurrent reuses cannot
    both win. Not committed here — the router's single commit persists it.
    """
    result = await session.execute(
        update(RefreshToken)
        .where(
            col(RefreshToken.id) == record.id,
            col(RefreshToken.grace_used_at).is_(None),
        )
        .values(grace_used_at=now)
    )
    return result.rowcount == 1


async def _successor_is_live(record: RefreshToken, session: AsyncSession) -> bool:
    if record.replaced_by_id is None:
        return False
    successor = await session.get(RefreshToken, record.replaced_by_id)
    return successor is not None and not successor.revoked


async def revoke_refresh_token(
    token_hash: str,
    session: AsyncSession,
) -> None:
    """Mark a single refresh token as revoked.

    Does NOT commit — caller commits once.
    """
    record = (
        await session.exec(
            select(RefreshToken).where(RefreshToken.token_hash == token_hash)
        )
    ).first()
    if record:
        record.revoked = True
        session.add(record)


async def revoke_all_refresh_tokens(
    user_id: int,
    session: AsyncSession,
) -> int:
    """Mark all refresh tokens for a user as revoked.

    Returns count of revoked tokens.
    Does NOT commit — caller commits once.
    """
    result = await session.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id)
        .values(revoked=True)
    )
    return result.rowcount  # type: ignore[return-value]
