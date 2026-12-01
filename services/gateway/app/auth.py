from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import UUID

import jwt
from fastapi import Request

from cs_contracts import is_step_up_fresh
from cs_service_kit import Logger, forbidden, unauthorized

ORGANIZATION_HEADER = "x-organization-id"
RECORD_SIGN_IN_EVERY_MS = 5 * 60_000.0
TOUCH_SESSION_EVERY_MS = 60_000.0
_BEARER_RE = re.compile(r"^Bearer\s+(\S+)$", re.IGNORECASE)


@dataclass(frozen=True)
class SupabaseClaims:
    user_id: UUID
    session_id: UUID
    aal: str
    amr: list[dict[str, Any]]
    providers: list[str]
    email: str | None = None
    name: str | None = None
    avatar_url: str | None = None


class SupabaseTokenVerifier(Protocol):
    async def verify(self, token: str) -> SupabaseClaims: ...


class JwksSupabaseVerifier:
    """Verifies ES256 Supabase JWTs against the project's JWKS endpoint."""

    def __init__(self, supabase_url: str) -> None:
        self._issuer = f"{supabase_url.rstrip('/')}/auth/v1"
        self._jwk_client = jwt.PyJWKClient(f"{self._issuer}/.well-known/jwks.json", cache_keys=True)

    async def verify(self, token: str) -> SupabaseClaims:
        signing_key = self._jwk_client.get_signing_key_from_jwt(token)
        payload = jwt.decode(
            token,
            signing_key.key,
            algorithms=["ES256"],
            audience="authenticated",
            issuer=self._issuer,
            leeway=5,
        )
        return parse_supabase_payload(payload)


def parse_supabase_payload(payload: dict[str, Any]) -> SupabaseClaims:
    if payload.get("role") != "authenticated":
        raise ValueError("role must be authenticated")
    user_id = UUID(str(payload["sub"]))
    session_id = UUID(str(payload["session_id"]))
    aal = str(payload.get("aal") or "aal1")
    raw_amr = payload.get("amr") or []
    amr = [
        {"method": str(item["method"]), "timestamp": float(item["timestamp"])}
        for item in raw_amr
        if isinstance(item, dict) and "method" in item and "timestamp" in item
    ]
    raw_user_meta = payload.get("user_metadata")
    user_meta: dict[str, Any] = raw_user_meta if isinstance(raw_user_meta, dict) else {}
    raw_app_meta = payload.get("app_metadata")
    app_meta: dict[str, Any] = raw_app_meta if isinstance(raw_app_meta, dict) else {}

    def _clean(val: Any) -> str | None:
        if isinstance(val, str) and val.strip():
            return val.strip()
        return None

    name = (
        _clean(user_meta.get("full_name"))
        or _clean(user_meta.get("name"))
        or _clean(user_meta.get("user_name"))
    )
    providers_raw = app_meta.get("providers")
    providers = [str(p) for p in providers_raw] if isinstance(providers_raw, list) else []
    return SupabaseClaims(
        user_id=user_id,
        session_id=session_id,
        aal=aal,
        amr=amr,
        providers=providers,
        email=_clean(payload.get("email")),
        name=name,
        avatar_url=_clean(user_meta.get("avatar_url")),
    )


@dataclass(frozen=True)
class Principal:
    user_id: UUID
    session_id: UUID
    aal: str
    amr: list[dict[str, Any]]
    mfa_enrolled: bool
    providers: list[str]
    organization_id: UUID | None = None
    repository_ids: tuple[UUID, ...] | None = None


@dataclass(frozen=True)
class RepositoryScope:
    organization_id: UUID
    repository_ids: tuple[UUID, ...] | None = None


def scope_of(principal: Principal) -> RepositoryScope:
    if principal.organization_id is None:
        raise forbidden("organization_required", "Choose an organization with the X-Organization-Id header")
    return RepositoryScope(organization_id=principal.organization_id, repository_ids=principal.repository_ids)


@dataclass
class StepUpPolicy:
    minutes: int
    now_ms: Callable[[], float] = field(default_factory=lambda: lambda: time.time() * 1000.0)


def assert_step_up(principal: Principal, policy: StepUpPolicy) -> None:
    if principal.mfa_enrolled and not is_step_up_fresh(
        {"aal": principal.aal, "amr": principal.amr}, policy.now_ms(), policy.minutes
    ):
        raise forbidden(
            "mfa_required",
            f"Enter a code from your authenticator app; it counts for {policy.minutes} minutes",
        )


def _invalid_credentials() -> Exception:
    return unauthorized("invalid_credentials", "The supplied credentials are not valid")


class Authenticator:
    def __init__(
        self,
        *,
        sessions: Any,
        users: Any,
        supabase: SupabaseTokenVerifier | None,
        logger: Logger,
        now_ms: Callable[[], float] | None = None,
    ) -> None:
        self._sessions = sessions
        self._users = users
        self._supabase = supabase
        self._logger = logger
        self._now_ms = now_ms or (lambda: time.time() * 1000.0)
        self._recorded_at: dict[UUID, float] = {}
        self._touched: dict[UUID, tuple[float, str]] = {}

    async def authenticate(self, request: Request) -> Principal:
        auth_header = request.headers.get("authorization")
        if auth_header is None:
            raise unauthorized("unauthenticated", "Sign in and send your access token as a bearer token")
        m = _BEARER_RE.match(auth_header.strip())
        if not m:
            raise _invalid_credentials()
        if self._supabase is None:
            raise _invalid_credentials()
        try:
            claims = await self._supabase.verify(m.group(1))
        except Exception as exc:
            self._logger.warn("supabase token rejected", {"reason": str(exc)})
            raise _invalid_credentials() from exc

        active = await self._sessions.is_active(claims.session_id)
        if not active:
            raise unauthorized("session_revoked", "This session has been signed out; sign in again")
        mfa_enrolled = await self._sessions.has_authenticator(claims.user_id)

        now_val = self._now_ms()
        last_rec = self._recorded_at.get(claims.user_id)
        if last_rec is None or (now_val - last_rec) >= RECORD_SIGN_IN_EVERY_MS:
            await self._users.record_sign_in(
                user_id=claims.user_id,
                email=claims.email,
                name=claims.name,
                avatar_url=claims.avatar_url,
                at_ms=now_val,
            )
            self._recorded_at[claims.user_id] = now_val

        ip = request.headers.get("x-forwarded-for") or (request.client.host if request.client else None)
        ua = request.headers.get("user-agent")
        device = f"{ip or ''}|{ua or ''}"
        last_touch = self._touched.get(claims.session_id)
        if (
            last_touch is None
            or last_touch[1] != device
            or (now_val - last_touch[0]) >= TOUCH_SESSION_EVERY_MS
        ):
            self._touched[claims.session_id] = (now_val, device)
            try:
                await self._sessions.touch(
                    session_id=claims.session_id, user_id=claims.user_id, ip=ip, user_agent=ua, at_ms=now_val
                )
            except Exception as exc:
                self._touched.pop(claims.session_id, None)
                self._logger.warn("session device not recorded", {"error": str(exc)})

        user = await self._users.find_by_id(claims.user_id)
        memberships = user.memberships if user else []
        org_header = request.headers.get(ORGANIZATION_HEADER)
        chosen = None
        if org_header is not None:
            try:
                req_org = UUID(org_header)
            except ValueError as exc:
                raise forbidden(
                    "organization_forbidden", "You are not a member of that organization"
                ) from exc
            chosen = next((mem for mem in memberships if mem.organization_id == req_org), None)
            if chosen is None:
                raise forbidden("organization_forbidden", "You are not a member of that organization")
        elif len(memberships) == 1:
            chosen = memberships[0]

        return Principal(
            user_id=claims.user_id,
            session_id=claims.session_id,
            aal=claims.aal,
            amr=claims.amr,
            mfa_enrolled=mfa_enrolled,
            providers=claims.providers,
            organization_id=chosen.organization_id if chosen else None,
            repository_ids=tuple(chosen.repository_ids)
            if (chosen and chosen.repository_ids is not None)
            else None,
        )
