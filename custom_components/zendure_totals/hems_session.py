"""Session lifecycle for a future supported HEMS authorization provider.

No network endpoints, credentials or electrical commands are implemented here.
Only an explicitly enabled, validated provider may open an account session.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from time import monotonic
from typing import Protocol, Any


class SessionError(Exception):
    """Stable status code, never containing credentials."""


class SessionExpired(SessionError):
    """Provider has specifically confirmed expired/revoked session."""


class AuthorizationDenied(SessionError):
    """Permission, login, MFA, CAPTCHA or account restriction requires attention."""


class TemporaryUnavailable(SessionError):
    """Provider or network temporarily unavailable."""


@dataclass(frozen=True)
class Session:
    credential: Any = field(repr=False)
    expires_at: float | None = None  # monotonic clock


class SessionProvider(Protocol):
    async def login(self) -> Session: ...
    async def read_hems(self, session: Session) -> Any: ...


class HemsSessionManager:
    """Lazy, single-flight session acquisition for authorized read operations."""

    def __init__(self, provider: SessionProvider | None = None, *,
                 enabled=False, clock=monotonic, timeout=15.0,
                 retry_delay=300.0, max_delay=3600.0):
        self.provider = provider
        self.enabled = enabled
        self.clock = clock
        self.timeout = timeout
        self.retry_delay = retry_delay
        self.max_delay = max_delay
        self._lock = asyncio.Lock()
        self._session = None
        self._retry_after = 0.0
        self._failures = 0
        self._blocked = False
        self.status = "idle" if enabled and provider else "disabled"

    def _ensure_allowed(self):
        if not self.enabled or self.provider is None:
            raise SessionError("provider_unavailable")
        if self._blocked:
            raise AuthorizationDenied("manual_authorization_required")
        if self.clock() < self._retry_after:
            raise TemporaryUnavailable("backoff")

    def _failure(self):
        self._session = None
        self._failures += 1
        self._retry_after = self.clock() + min(self.max_delay, self.retry_delay * 2 ** min(self._failures - 1, 10))
        self.status = "backoff"

    def _deny(self):
        self._session = None
        self._blocked = True
        self.status = "authorization_required"

    async def _login(self):
        self._ensure_allowed()
        self.status = "connecting"
        try:
            session = await asyncio.wait_for(self.provider.login(), self.timeout)
            if not isinstance(session, Session) or session.credential is None or (
                session.expires_at is not None and session.expires_at <= self.clock()
            ):
                raise AuthorizationDenied("invalid_session")
        except AuthorizationDenied:
            self._deny()
            raise AuthorizationDenied("manual_authorization_required") from None
        except (SessionError, TimeoutError, OSError):
            self._failure()
            raise TemporaryUnavailable("login_unavailable") from None
        except Exception:
            self._failure()
            raise TemporaryUnavailable("login_unavailable") from None
        self._session = session
        self.status = "connected"
        return session

    async def read_hems(self, *, needed: bool):
        """Read only on demand; retry a confirmed expired session at most once."""
        if not needed:
            return None
        async with self._lock:
            self._ensure_allowed()
            if self._session is None or (
                self._session.expires_at is not None and self._session.expires_at <= self.clock()
            ):
                await self._login()
            for attempt in range(2):
                try:
                    data = await asyncio.wait_for(self.provider.read_hems(self._session), self.timeout)
                except SessionExpired:
                    self._session = None
                    if attempt:
                        self._failure()
                        raise TemporaryUnavailable("session_unstable") from None
                    # A second login is appropriate only for a provider-confirmed
                    # expired session, never a generic 401 or missing permission.
                    await self._login()
                except AuthorizationDenied:
                    self._deny()
                    raise AuthorizationDenied("manual_authorization_required") from None
                except (SessionError, TimeoutError, OSError):
                    self._failure()
                    raise TemporaryUnavailable("read_unavailable") from None
                except Exception:
                    self._failure()
                    raise TemporaryUnavailable("read_unavailable") from None
                else:
                    self._failures = 0
                    self._retry_after = 0.0
                    self.status = "connected"
                    return data

    async def reset_authorization(self):
        """Explicit reconfiguration only; not an automatic bypass."""
        async with self._lock:
            self._blocked = False
            self._session = None
            self._retry_after = 0.0
            self._failures = 0
            self.status = "idle" if self.enabled and self.provider else "disabled"
