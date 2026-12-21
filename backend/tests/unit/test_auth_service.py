from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

import src.db.models  # noqa: F401 — register all SQLModel tables
import src.auth.models  # noqa: F401 — register User/InviteCode tables
from src.auth import service as auth_service
from src.auth.models import User


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory = sessionmaker(  # type: ignore[call-overload]
        engine, class_=AsyncSession, expire_on_commit=False
    )
    async with factory() as session:
        yield session
    await engine.dispose()


# ---------------------------------------------------------------------------
# refresh_token
# ---------------------------------------------------------------------------


class TestRefreshToken:
    async def _seed_user(self, db_session: AsyncSession) -> User:
        user = User(email="user@example.com")
        db_session.add(user)
        await db_session.commit()
        await db_session.refresh(user)
        return user

    async def test_refresh_token_valid_returns_new_access_token(
        self, db_session: AsyncSession
    ) -> None:
        # Arrange — create user and opaque refresh token
        user = await self._seed_user(db_session)
        raw_token = await auth_service.create_refresh_token_record(user.id, db_session)
        await db_session.commit()

        # Act
        access_token, new_raw_token = await auth_service.refresh_token(raw_token, db_session)

        # Assert
        assert access_token
        assert new_raw_token
        assert new_raw_token != raw_token  # Token was rotated

    async def test_refresh_token_with_access_token_raises_401(
        self, db_session: AsyncSession
    ) -> None:
        # Arrange — pass an access JWT where an opaque refresh token is expected
        user = await self._seed_user(db_session)
        from src.auth.jwt import create_access_token
        access_tok = create_access_token(user.id)

        # Act & Assert — hash lookup fails for JWT
        with pytest.raises(HTTPException) as exc_info:
            await auth_service.refresh_token(access_tok, db_session)

        assert exc_info.value.status_code == 401

    async def test_refresh_token_invalid_token_raises_401(
        self, db_session: AsyncSession
    ) -> None:
        # Arrange — garbage token
        bad_token = "not.a.valid.token"

        # Act & Assert — hash not found in DB
        with pytest.raises(HTTPException) as exc_info:
            await auth_service.refresh_token(bad_token, db_session)

        assert exc_info.value.status_code == 401

    async def test_refresh_token_inactive_user_raises_401(
        self, db_session: AsyncSession
    ) -> None:
        # Arrange — deactivate the user
        user = await self._seed_user(db_session)
        raw_token = await auth_service.create_refresh_token_record(user.id, db_session)
        await db_session.commit()

        user.is_active = False
        db_session.add(user)
        await db_session.commit()

        # Act & Assert — user.is_active is False
        with pytest.raises(HTTPException) as exc_info:
            await auth_service.refresh_token(raw_token, db_session)

        assert exc_info.value.status_code == 401

    async def test_refresh_token_nonexistent_user_raises_401(
        self, db_session: AsyncSession
    ) -> None:
        # Arrange — create token for user 9999 who doesn't exist
        from src.auth.models import RefreshToken
        from src.auth.jwt import hash_token
        from datetime import datetime, timedelta, timezone
        import secrets

        raw_token = secrets.token_urlsafe(32)
        token_hash = hash_token(raw_token)
        expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=7)
        record = RefreshToken(
            token_hash=token_hash,
            user_id=9999,
            expires_at=expires_at,
        )
        db_session.add(record)
        await db_session.commit()

        # Act & Assert — user 9999 doesn't exist
        with pytest.raises(HTTPException) as exc_info:
            await auth_service.refresh_token(raw_token, db_session)

        assert exc_info.value.status_code == 401


class TestRefreshTokenReuseGrace:
    """A rotated token reused within seconds (two tabs, or a proxy replay) is
    a benign race, not theft: issue a fresh token instead of revoking all."""

    async def _rotated_pair(self, db_session: AsyncSession) -> tuple[str, str, int]:
        user = User(email="grace@example.com")
        db_session.add(user)
        await db_session.commit()
        await db_session.refresh(user)
        old_raw = await auth_service.create_refresh_token_record(user.id, db_session)
        await db_session.commit()
        _, successor_raw = await auth_service.refresh_token(old_raw, db_session)
        await db_session.commit()
        return old_raw, successor_raw, user.id

    async def _record(self, raw: str, db_session: AsyncSession) -> Any:
        from sqlmodel import select

        from src.auth.jwt import hash_token
        from src.auth.models import RefreshToken

        return (
            await db_session.exec(
                select(RefreshToken).where(RefreshToken.token_hash == hash_token(raw))
            )
        ).one()

    async def test_rotate_refresh_token_when_rotated_sets_replaced_at(
        self, db_session: AsyncSession
    ) -> None:
        old_raw, _, _ = await self._rotated_pair(db_session)

        old = await self._record(old_raw, db_session)

        assert old.revoked is True
        assert old.replaced_at is not None

    async def test_refresh_token_when_reused_within_grace_issues_new_token(
        self, db_session: AsyncSession
    ) -> None:
        old_raw, successor_raw, _ = await self._rotated_pair(db_session)

        access_token, new_raw = await auth_service.refresh_token(old_raw, db_session)
        await db_session.commit()

        assert access_token
        assert new_raw not in (old_raw, successor_raw)
        assert (await self._record(new_raw, db_session)).revoked is False

    async def test_rotate_refresh_token_when_rotated_links_successor(
        self, db_session: AsyncSession
    ) -> None:
        old_raw, successor_raw, _ = await self._rotated_pair(db_session)

        old = await self._record(old_raw, db_session)
        successor = await self._record(successor_raw, db_session)

        assert old.replaced_by_id == successor.id

    def test_grace_window_when_compared_exceeds_worker_write_timeout(self) -> None:
        # The Cloudflare Worker waits up to 30s on writes; a 504 retry must still
        # land inside the window (deploy/cloudflare-worker/worker.mjs).
        assert auth_service.REFRESH_REUSE_GRACE_SECONDS >= 60

    async def test_refresh_token_when_reused_within_grace_after_logout_all_revokes_all(
        self, db_session: AsyncSession
    ) -> None:
        old_raw, _, user_id = await self._rotated_pair(db_session)
        await auth_service.revoke_all_refresh_tokens(user_id, db_session)
        await db_session.commit()

        with pytest.raises(HTTPException) as exc_info:
            await auth_service.refresh_token(old_raw, db_session)

        assert exc_info.value.status_code == 401

    async def test_refresh_token_when_predecessor_reused_after_successor_logout_raises_401(
        self, db_session: AsyncSession
    ) -> None:
        from src.auth.jwt import hash_token

        old_raw, successor_raw, _ = await self._rotated_pair(db_session)
        await auth_service.revoke_refresh_token(hash_token(successor_raw), db_session)
        await db_session.commit()

        with pytest.raises(HTTPException) as exc_info:
            await auth_service.refresh_token(old_raw, db_session)

        assert exc_info.value.status_code == 401

    async def test_refresh_token_when_reused_within_grace_keeps_other_sessions(
        self, db_session: AsyncSession
    ) -> None:
        old_raw, successor_raw, _ = await self._rotated_pair(db_session)

        await auth_service.refresh_token(old_raw, db_session)
        await db_session.commit()

        assert (await self._record(successor_raw, db_session)).revoked is False

    async def test_refresh_token_when_reused_within_grace_by_inactive_user_raises_401(
        self, db_session: AsyncSession
    ) -> None:
        old_raw, _, user_id = await self._rotated_pair(db_session)
        user = await db_session.get(User, user_id)
        user.is_active = False
        db_session.add(user)
        await db_session.commit()

        with pytest.raises(HTTPException) as exc_info:
            await auth_service.refresh_token(old_raw, db_session)

        assert exc_info.value.status_code == 401

    async def test_refresh_token_when_reused_after_grace_revokes_all(
        self, db_session: AsyncSession
    ) -> None:
        from datetime import datetime, timedelta, timezone

        old_raw, successor_raw, _ = await self._rotated_pair(db_session)
        old = await self._record(old_raw, db_session)
        old.replaced_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            seconds=auth_service.REFRESH_REUSE_GRACE_SECONDS + 5
        )
        db_session.add(old)
        await db_session.commit()

        with pytest.raises(HTTPException) as exc_info:
            await auth_service.refresh_token(old_raw, db_session)

        assert exc_info.value.status_code == 401
        assert (await self._record(successor_raw, db_session)).revoked is True

    async def test_refresh_token_when_reused_within_grace_marks_grace_used(
        self, db_session: AsyncSession
    ) -> None:
        old_raw, _, _ = await self._rotated_pair(db_session)

        await auth_service.refresh_token(old_raw, db_session)
        await db_session.commit()

        assert (await self._record(old_raw, db_session)).grace_used_at is not None

    async def test_refresh_token_when_reused_twice_within_grace_issues_new_token(
        self, db_session: AsyncSession
    ) -> None:
        # Two lost responses in a row (Worker 504 on the refresh AND on its retry)
        # leave the browser holding the original token: the next try must not be
        # treated as theft.
        old_raw, _, _ = await self._rotated_pair(db_session)
        _, first_grace_raw = await auth_service.refresh_token(old_raw, db_session)
        await db_session.commit()

        access_token, second_grace_raw = await auth_service.refresh_token(
            old_raw, db_session
        )
        await db_session.commit()

        assert access_token
        assert second_grace_raw != first_grace_raw
        assert (await self._record(second_grace_raw, db_session)).revoked is False

    async def test_refresh_token_when_reused_twice_within_grace_revokes_previous_grace_token(
        self, db_session: AsyncSession
    ) -> None:
        # A copied token cannot mint unlimited sessions: each reuse replaces the
        # token the previous reuse issued, so at most one grace token is live.
        old_raw, _, _ = await self._rotated_pair(db_session)
        _, first_grace_raw = await auth_service.refresh_token(old_raw, db_session)
        await db_session.commit()

        await auth_service.refresh_token(old_raw, db_session)
        await db_session.commit()

        assert (await self._record(first_grace_raw, db_session)).revoked is True

    async def test_refresh_token_when_reused_twice_within_grace_keeps_successor(
        self, db_session: AsyncSession
    ) -> None:
        old_raw, successor_raw, _ = await self._rotated_pair(db_session)
        await auth_service.refresh_token(old_raw, db_session)
        await db_session.commit()

        await auth_service.refresh_token(old_raw, db_session)
        await db_session.commit()

        assert (await self._record(successor_raw, db_session)).revoked is False

    async def test_refresh_token_when_reused_within_grace_of_last_reuse_succeeds(
        self, db_session: AsyncSession
    ) -> None:
        # The window runs from the latest reuse, not the original rotation: the
        # retry chain (30s Worker timeout, retry, 30s timeout) outlasts 60s.
        from datetime import datetime, timedelta, timezone

        old_raw, _, _ = await self._rotated_pair(db_session)
        await auth_service.refresh_token(old_raw, db_session)
        await db_session.commit()
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        old = await self._record(old_raw, db_session)
        old.replaced_at = now - timedelta(seconds=auth_service.REFRESH_REUSE_GRACE_SECONDS + 30)
        old.grace_used_at = now - timedelta(seconds=10)
        db_session.add(old)
        await db_session.commit()

        access_token, _ = await auth_service.refresh_token(old_raw, db_session)

        assert access_token

    async def test_refresh_token_when_last_reuse_older_than_grace_revokes_all(
        self, db_session: AsyncSession
    ) -> None:
        from datetime import datetime, timedelta, timezone

        old_raw, successor_raw, _ = await self._rotated_pair(db_session)
        await auth_service.refresh_token(old_raw, db_session)
        await db_session.commit()
        stale = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            seconds=auth_service.REFRESH_REUSE_GRACE_SECONDS + 5
        )
        old = await self._record(old_raw, db_session)
        old.replaced_at = stale
        old.grace_used_at = stale
        db_session.add(old)
        await db_session.commit()

        with pytest.raises(HTTPException) as exc_info:
            await auth_service.refresh_token(old_raw, db_session)

        assert exc_info.value.status_code == 401
        assert (await self._record(successor_raw, db_session)).revoked is True

    async def test_refresh_token_when_reused_after_grace_token_was_used_revokes_all(
        self, db_session: AsyncSession
    ) -> None:
        # The client received the grace token and rotated it, so a later reuse of
        # the original token is not a lost-response retry: treat it as theft.
        old_raw, successor_raw, _ = await self._rotated_pair(db_session)
        _, grace_raw = await auth_service.refresh_token(old_raw, db_session)
        await db_session.commit()
        await auth_service.refresh_token(grace_raw, db_session)
        await db_session.commit()

        with pytest.raises(HTTPException) as exc_info:
            await auth_service.refresh_token(old_raw, db_session)

        assert exc_info.value.status_code == 401
        assert (await self._record(successor_raw, db_session)).revoked is True

    async def test_refresh_token_when_grace_token_rotated_normally_succeeds(
        self, db_session: AsyncSession
    ) -> None:
        old_raw, _, _ = await self._rotated_pair(db_session)
        _, grace_raw = await auth_service.refresh_token(old_raw, db_session)
        await db_session.commit()

        access_token, next_raw = await auth_service.refresh_token(grace_raw, db_session)
        await db_session.commit()

        assert access_token
        assert (await self._record(next_raw, db_session)).revoked is False

    async def test_refresh_token_when_reused_after_logout_revokes_all(
        self, db_session: AsyncSession
    ) -> None:
        from src.auth.jwt import hash_token

        old_raw, successor_raw, _ = await self._rotated_pair(db_session)
        await auth_service.revoke_refresh_token(hash_token(successor_raw), db_session)
        await db_session.commit()

        # successor was logged out (revoked, never replaced) — reuse is theft
        with pytest.raises(HTTPException) as exc_info:
            await auth_service.refresh_token(successor_raw, db_session)

        assert exc_info.value.status_code == 401


# ---------------------------------------------------------------------------
# create_invite
# ---------------------------------------------------------------------------


def _make_httpx_response(status_code: int, json_data: dict) -> MagicMock:
    """Build a mock httpx.Response."""
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data
    return resp


class TestGoogleUserinfo:
    """Unit tests for _google_userinfo — mocks httpx so the function body is exercised."""

    from src.auth.service import _google_userinfo  # import at class scope for consistent use

    def _mock_client(self, tokeninfo_resp: MagicMock, userinfo_resp: MagicMock) -> MagicMock:
        client = AsyncMock()
        # tokeninfo uses POST, userinfo uses GET — side_effect covers both in order
        client.post = AsyncMock(return_value=tokeninfo_resp)
        client.get = AsyncMock(return_value=userinfo_resp)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=client)
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm

    @pytest.mark.asyncio
    async def test_valid_token_with_matching_audience_succeeds(self) -> None:
        # Arrange
        from src.auth.service import _google_userinfo
        tokeninfo = _make_httpx_response(200, {"azp": "my-client-id", "email": "u@e.com"})
        userinfo = _make_httpx_response(200, {
            "sub": "123", "email": "u@e.com", "email_verified": True,
        })
        with patch("src.auth.service.httpx.AsyncClient", return_value=self._mock_client(tokeninfo, userinfo)):
            with patch("src.auth.service.get_settings") as mock_settings:
                mock_settings.return_value.google_client_id = "my-client-id"
                result = await _google_userinfo("tok")
        assert result["email"] == "u@e.com"

    @pytest.mark.asyncio
    async def test_audience_mismatch_raises_401(self) -> None:
        # Arrange — azp is a different client
        from src.auth.service import _google_userinfo
        tokeninfo = _make_httpx_response(200, {"azp": "other-client-id"})
        userinfo = _make_httpx_response(200, {"sub": "123", "email": "u@e.com", "email_verified": True})
        with patch("src.auth.service.httpx.AsyncClient", return_value=self._mock_client(tokeninfo, userinfo)):
            with patch("src.auth.service.get_settings") as mock_settings:
                mock_settings.return_value.google_client_id = "my-client-id"
                with pytest.raises(HTTPException) as exc:
                    await _google_userinfo("tok")
        assert exc.value.status_code == 401
        assert "mismatch" in exc.value.detail

    @pytest.mark.asyncio
    async def test_tokeninfo_non200_raises_401(self) -> None:
        # Arrange — tokeninfo returns non-200 (invalid/expired token)
        from src.auth.service import _google_userinfo
        tokeninfo = _make_httpx_response(400, {"error": "invalid_token"})
        userinfo = _make_httpx_response(200, {})
        with patch("src.auth.service.httpx.AsyncClient", return_value=self._mock_client(tokeninfo, userinfo)):
            with patch("src.auth.service.get_settings") as mock_settings:
                mock_settings.return_value.google_client_id = "my-client-id"
                with pytest.raises(HTTPException) as exc:
                    await _google_userinfo("bad-token")
        assert exc.value.status_code == 401

    @pytest.mark.asyncio
    async def test_userinfo_non200_raises_401(self) -> None:
        # Arrange — tokeninfo passes but userinfo returns non-200
        # (token revoked between the two calls)
        from src.auth.service import _google_userinfo
        tokeninfo = _make_httpx_response(200, {"azp": "my-client-id"})
        userinfo = _make_httpx_response(401, {"error": "invalid_token"})
        with patch("src.auth.service.httpx.AsyncClient", return_value=self._mock_client(tokeninfo, userinfo)):
            with patch("src.auth.service.get_settings") as mock_settings:
                mock_settings.return_value.google_client_id = "my-client-id"
                with pytest.raises(HTTPException) as exc:
                    await _google_userinfo("tok")
        assert exc.value.status_code == 401

    @pytest.mark.asyncio
    async def test_unverified_email_raises_401(self) -> None:
        # Arrange — email not verified
        from src.auth.service import _google_userinfo
        tokeninfo = _make_httpx_response(200, {"azp": "my-client-id"})
        userinfo = _make_httpx_response(200, {
            "sub": "123", "email": "u@e.com", "email_verified": False,
        })
        with patch("src.auth.service.httpx.AsyncClient", return_value=self._mock_client(tokeninfo, userinfo)):
            with patch("src.auth.service.get_settings") as mock_settings:
                mock_settings.return_value.google_client_id = "my-client-id"
                with pytest.raises(HTTPException) as exc:
                    await _google_userinfo("tok")
        assert exc.value.status_code == 401
        assert "not verified" in exc.value.detail

    @pytest.mark.asyncio
    async def test_network_error_raises_503(self) -> None:
        # Arrange — Google service unreachable
        from src.auth.service import _google_userinfo
        client = AsyncMock()
        client.post = AsyncMock(side_effect=httpx.ConnectError("unreachable"))
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=client)
        cm.__aexit__ = AsyncMock(return_value=False)
        with patch("src.auth.service.httpx.AsyncClient", return_value=cm):
            with patch("src.auth.service.get_settings") as mock_settings:
                mock_settings.return_value.google_client_id = "my-client-id"
                with pytest.raises(HTTPException) as exc:
                    await _google_userinfo("tok")
        assert exc.value.status_code == 503
        assert "unavailable" in exc.value.detail

    @pytest.mark.asyncio
    async def test_skips_audience_check_when_client_id_not_configured(self) -> None:
        # Arrange — no google_client_id configured (dev/test env)
        from src.auth.service import _google_userinfo
        userinfo = _make_httpx_response(200, {
            "sub": "123", "email": "u@e.com", "email_verified": True,
        })
        client = AsyncMock()
        client.get = AsyncMock(return_value=userinfo)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=client)
        cm.__aexit__ = AsyncMock(return_value=False)
        with patch("src.auth.service.httpx.AsyncClient", return_value=cm):
            with patch("src.auth.service.get_settings") as mock_settings:
                mock_settings.return_value.google_client_id = ""
                result = await _google_userinfo("tok")
        assert result["sub"] == "123"
        # Only one HTTP call (GET userinfo) — POST tokeninfo was skipped
        assert client.get.call_count == 1
        assert client.post.call_count == 0


class TestCreateInvite:
    async def test_create_invite_returns_invite_with_code(
        self, db_session: AsyncSession
    ) -> None:
        # Arrange
        admin = User(email="admin@example.com")
        db_session.add(admin)
        await db_session.commit()
        await db_session.refresh(admin)

        # Act — lines 144-149
        invite = await auth_service.create_invite(admin, db_session)

        # Assert
        assert invite.id is not None
        assert invite.code
        assert len(invite.code) > 0
        assert invite.created_by == admin.id
        assert invite.used_by is None
