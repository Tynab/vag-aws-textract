import asyncio
import time
import uuid
from collections import defaultdict, deque
from datetime import UTC, datetime, timedelta
from threading import Lock

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from pwdlib import PasswordHash
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import User

password_hasher = PasswordHash.recommended()
# Checked when the e-mail is unknown, so a failed login takes as long whether or not
# the account exists.
_DUMMY_HASH = password_hasher.hash(uuid.uuid4().hex)
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login")


# Argon2 takes ~70 ms of CPU: run it off the event loop, a few at a time, so a burst of
# logins cannot stall every other request.
_hash_slots = asyncio.Semaphore(settings.max_concurrent_password_hashes)


def _verify(password: str, password_hash: str | None) -> bool:
    if password_hash is None:
        password_hasher.verify(password, _DUMMY_HASH)
        return False
    return password_hasher.verify(password, password_hash)


async def hash_password(password: str) -> str:
    async with _hash_slots:
        return await asyncio.to_thread(password_hasher.hash, password)


async def verify_password(password: str, password_hash: str | None) -> bool:
    async with _hash_slots:
        return await asyncio.to_thread(_verify, password, password_hash)


def client_ip(request: Request) -> str:
    """The caller's address as the closest proxy reports it.

    The web app's proxy passes X-Forwarded-For on; a load balancer in front of it appends
    the real client address, which is the last entry. Without such a load balancer the
    header can be forged, so per-IP limits are only as good as the deployment in front.
    """
    forwarded = request.headers.get("x-forwarded-for", "")
    if last := forwarded.split(",")[-1].strip():
        return last
    return request.client.host if request.client else "unknown"


def decode_token(token: str) -> tuple[uuid.UUID, int]:
    """Check signature and expiry; returns (user id, token version). Raises on failure."""
    payload = jwt.decode(
        token,
        settings.app_secret_key,
        algorithms=["HS256"],
        options={"require": ["exp", "sub", "ver"]},
    )
    return uuid.UUID(payload["sub"]), int(payload["ver"])


def create_token(user: User) -> str:
    issued = datetime.now(UTC)
    payload = {
        "sub": str(user.id),
        "ver": user.token_version,
        "iat": issued,
        "exp": issued + timedelta(minutes=settings.access_token_minutes),
    }
    return jwt.encode(payload, settings.app_secret_key, algorithm="HS256")


async def current_user(
    token: str = Depends(oauth2_scheme), db: AsyncSession = Depends(get_db)
) -> User:
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Phiên đăng nhập không hợp lệ hoặc đã hết hạn",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        user_id, version = decode_token(token)
    except (jwt.PyJWTError, KeyError, TypeError, ValueError):
        raise unauthorized from None
    user = await db.get(User, user_id)
    if user is None or user.token_version != version:
        raise unauthorized
    return user


class AttemptLimiter:
    """Counts events per key (an e-mail, an IP, ...) inside a sliding window.

    It lives in the API process, so each replica keeps its own count; put a shared
    limiter (gateway or Redis) in front when running several replicas.
    """

    def __init__(self, max_attempts: int, window_seconds: int) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._attempts: dict[str, deque[float]] = defaultdict(deque)
        self._lock = Lock()

    def retry_after(self, key: str) -> int:
        now = time.monotonic()
        with self._lock:
            attempts = self._attempts.get(key)
            if not attempts:
                return 0
            while attempts and now - attempts[0] > self.window_seconds:
                attempts.popleft()
            if not attempts:
                del self._attempts[key]
                return 0
            if len(attempts) < self.max_attempts:
                return 0
            return max(1, int(self.window_seconds - (now - attempts[0])))

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._attempts[key].append(now)
            # Drop keys nobody has used for a whole window, so memory stays bounded.
            if len(self._attempts) > 10_000:
                for stale in [
                    k
                    for k, v in self._attempts.items()
                    if not v or now - v[-1] > self.window_seconds
                ]:
                    del self._attempts[stale]

    def reset(self, key: str) -> None:
        with self._lock:
            self._attempts.pop(key, None)


# Wrong passwords for one e-mail from one IP: a guesser is stopped without letting anyone
# else lock the account owner out from another address.
failed_logins = AttemptLimiter(settings.login_max_failed_attempts, settings.login_lockout_seconds)
# Wrong passwords from one IP across all e-mails (password spraying).
failed_logins_per_ip = AttemptLimiter(
    settings.login_max_failed_per_ip, settings.login_lockout_seconds
)
registrations = AttemptLimiter(settings.registrations_per_ip_per_hour, 3600)
