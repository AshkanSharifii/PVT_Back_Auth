from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.core.ids import new_id, new_opaque_token
from app.core.kafka import publish_auth_event
from app.core.mfa import generate_totp_secret, provisioning_uri, verify_totp
from app.core.permissions import permissions_for_roles
from app.core.plans import PUBLIC_PLANS, get_plan, is_plan_id, plan_amount_rial
from app.core.redis import delete_key, delete_prefix, get_json, rate_limit, set_json
from app.core.security import (
    create_access_token,
    hash_password,
    hash_token,
    refresh_expiry,
    verify_password,
)
from app.core.sms import SmsError, normalize_iran_phone, sms_client
from app.core.zarinpal import ZarinPalError, zarinpal_client
from app.db.models import (
    AuthAuditEvent,
    Department,
    Invite,
    Language,
    Membership,
    MembershipStatus,
    RefreshToken,
    SignupPaymentStatus,
    SignupRequest,
    SitePlan,
    Tenant,
    User,
    Workplace,
    WorkplaceStatus,
    WorkplaceType,
)
from app.schemas.auth import (
    CheckoutSession,
    DepartmentOut,
    MembershipOption,
    PlanOut,
    SessionUser,
    SignupOut,
    SignupRegisterResponse,
    TokenPair,
    WorkplaceOut,
)

settings = get_settings()


class AuthError(Exception):
    def __init__(self, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _normalize_email(email: str) -> str:
    return email.strip().lower()


def _normalize_phone(phone: str) -> str:
    # Canonical storage / redis key form for Iran mobiles.
    return normalize_iran_phone(phone)


def _normalize_medical_council_number(value: str) -> str:
    return "".join(ch for ch in value.strip() if ch.isalnum() or ch in {"-", "_"})


def _signup_fallback_email(*, phone: str) -> str:
    """Internal unique mailbox only — product sign-in is phone, not email."""
    normalized_phone = "".join(ch for ch in phone if ch.isdigit())
    seed = normalized_phone or new_opaque_token()[:8]
    # Use a non-reserved domain — EmailStr rejects `.local` (special-use).
    return f"user-{seed}@users.tebnote.app"


def _is_synthetic_account_email(email: str | None) -> bool:
    value = (email or "").strip().lower()
    return value.endswith("@users.tebnote.app") or value.endswith("@tebnote.local")


def _public_account_email(email: str | None) -> str:
    """Hide internal phone-derived placeholders from API/session payloads."""
    if _is_synthetic_account_email(email):
        return ""
    return (email or "").strip()


def _signup_fallback_password() -> str:
    token = new_opaque_token()
    return f"TebNote#{token[:10]}"


def _generate_otp_code() -> str:
    if settings.allow_otp_demo:
        return settings.otp_demo_code
    return str(int.from_bytes(new_opaque_token().encode("utf-8")[:4], "big") % 1_000_000).zfill(6)


async def _revoke_all_refresh_tokens(db: AsyncSession, user_id: str) -> int:
    result = await db.execute(
        select(RefreshToken).where(
            RefreshToken.user_id == user_id,
            RefreshToken.revoked_at.is_(None),
        )
    )
    count = 0
    now = datetime.now(UTC)
    for row in result.scalars().all():
        row.revoked_at = now
        count += 1
    await delete_key(f"session:{user_id}")
    await delete_prefix(f"me:{user_id}")
    return count


async def _store_and_send_otp(
    *,
    phone: str,
    purpose: str,
    ip_address: str | None = None,
) -> dict:
    allowed = await rate_limit(
        f"rl:otp:{ip_address or 'unknown'}",
        limit=settings.rate_limit_otp_per_minute,
    )
    if not allowed:
        raise AuthError("Too many OTP requests. Try again later.", status_code=429)

    normalized = _normalize_phone(phone)
    if len(normalized) < 10:
        raise AuthError("Invalid phone number.", status_code=400)

    code = _generate_otp_code()
    await set_json(
        f"otp:{purpose}:{normalized}",
        {"phone": normalized, "code": code, "attempts": 0, "purpose": purpose},
        ttl_seconds=settings.otp_ttl_seconds,
    )
    try:
        send_result = await sms_client.send_otp(phone=normalized, code=code)
    except SmsError as exc:
        await delete_key(f"otp:{purpose}:{normalized}")
        raise AuthError(exc.message, status_code=exc.status_code) from exc

    await publish_auth_event(
        "otp.sent",
        {"phone": normalized, "purpose": purpose, "sent": send_result.get("sent")},
    )
    demo_code = None
    if settings.allow_otp_demo and not send_result.get("sent"):
        # Local-only: never returned in production or when SMS is live.
        demo_code = code
    return {
        "ok": True,
        "expires_in_sec": settings.otp_ttl_seconds,
        "demo_code": demo_code,
        "sms_sent": bool(send_result.get("sent")),
    }


async def _verify_otp(*, phone: str, code: str, purpose: str, consume: bool = True) -> str:
    """Validate an OTP. When consume=False, leave the challenge so MFA can retry."""
    normalized = _normalize_phone(phone)
    key = f"otp:{purpose}:{normalized}"
    challenge = await get_json(key)
    if not challenge or challenge.get("phone") != normalized:
        raise AuthError("No active verification for this phone. Resend the code.", status_code=400)
    attempts = int(challenge.get("attempts", 0))
    if attempts >= settings.otp_max_attempts:
        await delete_key(key)
        raise AuthError("Too many attempts. Resend a new code.", status_code=400)
    entered = "".join(ch for ch in code if ch.isdigit())
    if entered != challenge.get("code"):
        challenge["attempts"] = attempts + 1
        await set_json(key, challenge, ttl_seconds=settings.otp_ttl_seconds)
        raise AuthError("Incorrect code.", status_code=400)
    if consume:
        await delete_key(key)
        await publish_auth_event("otp.verified", {"phone": normalized, "purpose": purpose})
    return normalized


async def _consume_otp(*, phone: str, code: str, purpose: str) -> str:
    return await _verify_otp(phone=phone, code=code, purpose=purpose, consume=True)


async def _audit(
    db: AsyncSession,
    *,
    event_type: str,
    user_id: str | None,
    payload: dict,
    ip_address: str | None = None,
) -> None:
    db.add(
        AuthAuditEvent(
            id=new_id("aud"),
            user_id=user_id,
            event_type=event_type,
            payload=payload,
            ip_address=ip_address,
        )
    )
    await publish_auth_event(event_type, {"user_id": user_id, **payload})


def to_session_user(user: User, membership: Membership) -> SessionUser:
    workplace = membership.workplace
    if workplace is None:
        raise AuthError("Workplace not found.", status_code=500)
    return SessionUser(
        id=user.id,
        email=_public_account_email(user.email),
        display_name=user.display_name,
        preferred_language=user.preferred_language.value,  # type: ignore[arg-type]
        roles=list(membership.roles),  # type: ignore[arg-type]
        permissions=permissions_for_roles(list(membership.roles)),
        membership_id=membership.id,
        workplace_id=membership.workplace_id,
        workplace_name=workplace.display_name,
        tenant_id=workplace.tenant_id,
        department_id=membership.department_id,
    )


async def _load_user_by_email(db: AsyncSession, email: str) -> User | None:
    result = await db.execute(
        select(User)
        .options(
            selectinload(User.memberships)
            .selectinload(Membership.workplace)
            .selectinload(Workplace.tenant),
            selectinload(User.memberships).selectinload(Membership.department),
        )
        .where(func.lower(User.email) == _normalize_email(email))
    )
    return result.scalar_one_or_none()


async def _load_user_by_id(db: AsyncSession, user_id: str) -> User | None:
    result = await db.execute(
        select(User)
        .options(
            selectinload(User.memberships)
            .selectinload(Membership.workplace)
            .selectinload(Workplace.tenant),
            selectinload(User.memberships).selectinload(Membership.department),
        )
        .where(User.id == user_id)
    )
    return result.scalar_one_or_none()


def _pick_membership(user: User, membership_id: str | None) -> Membership:
    active = [m for m in user.memberships if m.status == MembershipStatus.active]
    if membership_id:
        match = next((m for m in active if m.id == membership_id), None)
        if not match:
            raise AuthError("Membership not found or inactive.", status_code=400)
        _assert_workplace_active(match)
        return match
    if not active:
        raise AuthError("No active workplace membership for this account.", status_code=403)
    membership = active[0]
    _assert_workplace_active(membership)
    return membership


def _assert_workplace_active(membership: Membership) -> None:
    """Block login into sites that are still awaiting signup payment."""
    workplace = membership.workplace
    if workplace is not None and workplace.status != WorkplaceStatus.active:
        raise AuthError(
            "Complete payment to activate this site before signing in.",
            status_code=403,
        )


async def _issue_tokens(
    db: AsyncSession,
    *,
    user: User,
    membership: Membership,
    user_agent: str | None = None,
    ip_address: str | None = None,
) -> TokenPair:
    access = create_access_token(
        subject=user.id,
        membership_id=membership.id,
        extra={
            "tenant_id": membership.workplace.tenant_id if membership.workplace else "",
            "workplace_id": membership.workplace_id,
            "roles": list(membership.roles or []),
            "department_id": membership.department_id,
        },
    )
    refresh = new_opaque_token()
    db.add(
        RefreshToken(
            id=new_id("rt"),
            user_id=user.id,
            membership_id=membership.id,
            token_hash=hash_token(refresh),
            expires_at=refresh_expiry(),
            user_agent=user_agent,
            ip_address=ip_address,
        )
    )
    session = to_session_user(user, membership)
    # Store session pointer in Redis for fast currentSession lookups / revoke.
    await set_json(
        f"session:{user.id}",
        {
            "user_id": user.id,
            "membership_id": membership.id,
            "email": user.email,
        },
        ttl_seconds=settings.refresh_token_expire_days * 24 * 3600,
    )
    return TokenPair(
        access_token=access,
        refresh_token=refresh,
        expires_in=settings.access_token_expire_minutes * 60,
        user=session,
    )


async def login(
    db: AsyncSession,
    *,
    email: str,
    password: str,
    membership_id: str | None = None,
    mfa_code: str | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> TokenPair:
    allowed = await rate_limit(
        f"rl:login:{ip_address or 'unknown'}",
        limit=settings.rate_limit_login_per_minute,
    )
    if not allowed:
        raise AuthError("Too many login attempts. Try again later.", status_code=429)

    user = await _load_user_by_email(db, email)
    if not user or not verify_password(password, user.password_hash):
        await _audit(
            db,
            event_type="login.failed",
            user_id=user.id if user else None,
            payload={"email": _normalize_email(email)},
            ip_address=ip_address,
        )
        await db.commit()
        raise AuthError("Invalid email or password.", status_code=401)

    if user.status != MembershipStatus.active:
        raise AuthError("Account is not active.", status_code=403)

    if user.mfa_enabled:
        if not mfa_code or not user.mfa_secret or not verify_totp(user.mfa_secret, mfa_code):
            await _audit(
                db,
                event_type="login.mfa_failed",
                user_id=user.id,
                payload={},
                ip_address=ip_address,
            )
            await db.commit()
            raise AuthError("MFA code required or invalid.", status_code=401)

    membership = _pick_membership(user, membership_id)
    tokens = await _issue_tokens(
        db,
        user=user,
        membership=membership,
        user_agent=user_agent,
        ip_address=ip_address,
    )
    await _audit(
        db,
        event_type="login.succeeded",
        user_id=user.id,
        payload={"membership_id": membership.id},
        ip_address=ip_address,
    )
    await db.commit()
    return tokens


async def login_with_phone_password(
    db: AsyncSession,
    *,
    phone: str,
    password: str,
    membership_id: str | None = None,
    mfa_code: str | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> TokenPair:
    allowed = await rate_limit(
        f"rl:login:{ip_address or 'unknown'}",
        limit=settings.rate_limit_login_per_minute,
    )
    if not allowed:
        raise AuthError("Too many login attempts. Try again later.", status_code=429)

    user = await _load_user_by_phone(db, phone)
    if not user or not verify_password(password, user.password_hash):
        await _audit(
            db,
            event_type="login.failed",
            user_id=user.id if user else None,
            payload={"phone": _normalize_phone(phone)},
            ip_address=ip_address,
        )
        await db.commit()
        raise AuthError("Invalid phone or password.", status_code=401)

    if user.status != MembershipStatus.active:
        raise AuthError("Account is not active.", status_code=403)

    if user.mfa_enabled:
        if not mfa_code or not user.mfa_secret or not verify_totp(user.mfa_secret, mfa_code):
            await _audit(
                db,
                event_type="login.mfa_failed",
                user_id=user.id,
                payload={},
                ip_address=ip_address,
            )
            await db.commit()
            raise AuthError("MFA code required or invalid.", status_code=401)

    membership = _pick_membership(user, membership_id)
    tokens = await _issue_tokens(
        db,
        user=user,
        membership=membership,
        user_agent=user_agent,
        ip_address=ip_address,
    )
    await _audit(
        db,
        event_type="login.succeeded",
        user_id=user.id,
        payload={"membership_id": membership.id},
        ip_address=ip_address,
    )
    await db.commit()
    return tokens


async def logout(
    db: AsyncSession,
    *,
    user_id: str,
    refresh_token: str | None = None,
) -> None:
    if refresh_token:
        token_h = hash_token(refresh_token)
        result = await db.execute(
            select(RefreshToken).where(
                RefreshToken.token_hash == token_h,
                RefreshToken.user_id == user_id,
            )
        )
        row = result.scalar_one_or_none()
        if row and row.revoked_at is None:
            row.revoked_at = datetime.now(UTC)
    await delete_key(f"session:{user_id}")
    await delete_prefix(f"me:{user_id}")
    await _audit(db, event_type="logout", user_id=user_id, payload={})
    await db.commit()


async def logout_all(db: AsyncSession, *, user_id: str) -> dict:
    revoked = await _revoke_all_refresh_tokens(db, user_id)
    await _audit(
        db,
        event_type="logout.all",
        user_id=user_id,
        payload={"revoked": revoked},
    )
    await db.commit()
    return {"ok": True, "revoked": revoked}

async def refresh_session(
    db: AsyncSession,
    *,
    refresh_token: str,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> TokenPair:
    token_h = hash_token(refresh_token)
    result = await db.execute(select(RefreshToken).where(RefreshToken.token_hash == token_h))
    row = result.scalar_one_or_none()
    if not row or row.revoked_at is not None or row.expires_at < datetime.now(UTC):
        raise AuthError("Invalid or expired refresh token.", status_code=401)

    row.revoked_at = datetime.now(UTC)
    user = await _load_user_by_id(db, row.user_id)
    if not user or user.status != MembershipStatus.active:
        raise AuthError("Account is not active.", status_code=403)
    membership = _pick_membership(user, row.membership_id)
    tokens = await _issue_tokens(
        db,
        user=user,
        membership=membership,
        user_agent=user_agent,
        ip_address=ip_address,
    )
    await db.commit()
    return tokens


async def current_session(db: AsyncSession, *, user_id: str, membership_id: str) -> SessionUser:
    cache_key = f"me:{user_id}:{membership_id}"
    if settings.me_cache_ttl_seconds > 0:
        cached = await get_json(cache_key)
        if cached:
            return SessionUser.model_validate(cached)

    user = await _load_user_by_id(db, user_id)
    if not user or user.status != MembershipStatus.active:
        raise AuthError("Not authenticated.", status_code=401)
    membership = _pick_membership(user, membership_id)
    session = to_session_user(user, membership)
    if settings.me_cache_ttl_seconds > 0:
        await set_json(
            cache_key,
            session.model_dump(by_alias=False),
            ttl_seconds=settings.me_cache_ttl_seconds,
        )
    return session


async def _load_user_by_phone(db: AsyncSession, phone: str) -> User | None:
    normalized = _normalize_phone(phone)
    # Match common stored forms.
    candidates = {normalized}
    if normalized.startswith("98") and len(normalized) == 12:
        candidates.add("0" + normalized[2:])
        candidates.add("+" + normalized)
    result = await db.execute(
        select(User)
        .options(
            selectinload(User.memberships)
            .selectinload(Membership.workplace)
            .selectinload(Workplace.tenant),
            selectinload(User.memberships).selectinload(Membership.department),
        )
        .where(User.phone.in_(candidates))
    )
    return result.scalar_one_or_none()


async def request_password_reset(
    db: AsyncSession,
    *,
    phone: str,
    ip_address: str | None = None,
) -> dict:
    """Send password-reset OTP over SMS (sms.ir). Always returns ok to avoid enumeration."""
    user = await _load_user_by_phone(db, phone)
    if not user:
        # Do not reveal whether the phone exists.
        return {
            "ok": True,
            "expires_in_sec": settings.otp_ttl_seconds,
            "demo_code": None,
            "sms_sent": False,
        }

    result = await _store_and_send_otp(
        phone=phone,
        purpose="password_reset",
        ip_address=ip_address,
    )
    await _audit(
        db,
        event_type="password.reset_requested",
        user_id=user.id,
        payload={"phone": _normalize_phone(phone)},
        ip_address=ip_address,
    )
    await db.commit()
    return result


async def reset_password(
    db: AsyncSession,
    *,
    phone: str,
    code: str,
    password: str,
) -> None:
    if len(password) < settings.password_min_length:
        raise AuthError(
            f"Password must be at least {settings.password_min_length} characters.",
            status_code=400,
        )
    normalized = await _consume_otp(phone=phone, code=code, purpose="password_reset")
    user = await _load_user_by_phone(db, normalized)
    if not user:
        raise AuthError("Invalid or expired reset code.", status_code=400)
    user.password_hash = hash_password(password)
    revoked = await _revoke_all_refresh_tokens(db, user.id)
    await _audit(
        db,
        event_type="password.reset_completed",
        user_id=user.id,
        payload={"phone": normalized, "revoked_sessions": revoked},
    )
    await db.commit()


async def accept_invite(
    db: AsyncSession,
    *,
    token: str,
    password: str,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> TokenPair:
    if len(password) < settings.password_min_length:
        raise AuthError(
            f"Password must be at least {settings.password_min_length} characters.",
            status_code=400,
        )
    token_h = hash_token(token)
    result = await db.execute(select(Invite).where(Invite.token_hash == token_h))
    invite = result.scalar_one_or_none()
    if (
        not invite
        or invite.revoked_at is not None
        or invite.accepted_at is not None
        or invite.expires_at < datetime.now(UTC)
    ):
        raise AuthError("Invalid or expired invite token.", status_code=400)

    user = await _load_user_by_id(db, invite.user_id)
    if not user:
        raise AuthError("Invite not found.", status_code=404)

    membership = next((m for m in user.memberships if m.id == invite.membership_id), None)
    if not membership:
        raise AuthError("No membership available for invite.", status_code=400)

    user.password_hash = hash_password(password)
    user.status = MembershipStatus.active
    membership.status = MembershipStatus.active
    invite.accepted_at = datetime.now(UTC)

    tokens = await _issue_tokens(
        db,
        user=user,
        membership=membership,
        user_agent=user_agent,
        ip_address=ip_address,
    )
    await _audit(
        db,
        event_type="invite.accepted",
        user_id=user.id,
        payload={"membership_id": membership.id},
        ip_address=ip_address,
    )
    await db.commit()
    return tokens


async def switch_membership(
    db: AsyncSession,
    *,
    user_id: str,
    membership_id: str,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> TokenPair:
    user = await _load_user_by_id(db, user_id)
    if not user:
        raise AuthError("Not authenticated.", status_code=401)
    membership = _pick_membership(user, membership_id)
    tokens = await _issue_tokens(
        db,
        user=user,
        membership=membership,
        user_agent=user_agent,
        ip_address=ip_address,
    )
    await _audit(
        db,
        event_type="membership.switched",
        user_id=user.id,
        payload={"membership_id": membership.id},
        ip_address=ip_address,
    )
    await db.commit()
    return tokens


async def change_email(
    db: AsyncSession,
    *,
    user_id: str,
    membership_id: str,
    new_email: str,
) -> SessionUser:
    """Signed-in users (phone OTP session) can add/update email without a password."""
    user = await _load_user_by_id(db, user_id)
    if not user:
        raise AuthError("Not authenticated.", status_code=401)
    normalized = _normalize_email(new_email)
    if normalized == user.email.lower():
        raise AuthError("New email is the same as the current email.", status_code=400)
    existing = await _load_user_by_email(db, normalized)
    if existing and existing.id != user.id:
        raise AuthError("That email is already in use.", status_code=409)
    user.email = normalized
    membership = _pick_membership(user, membership_id)
    await _audit(
        db,
        event_type="email.changed",
        user_id=user.id,
        payload={"email": normalized},
    )
    await db.commit()
    return to_session_user(user, membership)


async def change_password(
    db: AsyncSession,
    *,
    user_id: str,
    new_password: str,
) -> None:
    """Signed-in users can set/replace password; no current password (OTP login first)."""
    user = await _load_user_by_id(db, user_id)
    if not user:
        raise AuthError("Not authenticated.", status_code=401)
    if len(new_password) < settings.password_min_length:
        raise AuthError(
            f"New password must be at least {settings.password_min_length} characters.",
            status_code=400,
        )
    if user.password_hash and verify_password(new_password, user.password_hash):
        raise AuthError("New password must be different from the current password.", status_code=400)
    user.password_hash = hash_password(new_password)
    revoked = await _revoke_all_refresh_tokens(db, user.id)
    await _audit(
        db,
        event_type="password.changed",
        user_id=user.id,
        payload={"revoked_sessions": revoked},
    )
    await db.commit()


def _user_has_privileged_role(user: User) -> bool:
    return any(
        m.status == MembershipStatus.active
        and any(role in {"admin", "owner"} for role in (m.roles or []))
        for m in user.memberships
    )


async def mfa_setup_start(db: AsyncSession, *, user_id: str) -> dict:
    user = await _load_user_by_id(db, user_id)
    if not user:
        raise AuthError("Not authenticated.", status_code=401)
    if not _user_has_privileged_role(user):
        raise AuthError("MFA setup is available for admin/owner accounts.", status_code=403)
    secret = generate_totp_secret()
    user.mfa_secret = secret
    user.mfa_enabled = False
    await delete_prefix(f"me:{user.id}")
    await db.commit()
    return {
        "secret": secret,
        "otpauth_url": provisioning_uri(
            secret=secret,
            email=user.email,
            issuer=settings.mfa_issuer,
        ),
    }


async def mfa_setup_confirm(db: AsyncSession, *, user_id: str, code: str) -> dict:
    user = await _load_user_by_id(db, user_id)
    if not user or not user.mfa_secret:
        raise AuthError("Start MFA setup first.", status_code=400)
    if not verify_totp(user.mfa_secret, code):
        raise AuthError("Invalid MFA code.", status_code=400)
    user.mfa_enabled = True
    await _revoke_all_refresh_tokens(db, user.id)
    await _audit(db, event_type="mfa.enabled", user_id=user.id, payload={})
    await db.commit()
    return {"ok": True, "mfa_enabled": True}


async def mfa_disable(
    db: AsyncSession,
    *,
    user_id: str,
    current_password: str,
    code: str,
) -> dict:
    user = await _load_user_by_id(db, user_id)
    if not user:
        raise AuthError("Not authenticated.", status_code=401)
    if not verify_password(current_password, user.password_hash):
        raise AuthError("Current password is incorrect.", status_code=400)
    if not user.mfa_enabled or not user.mfa_secret or not verify_totp(user.mfa_secret, code):
        raise AuthError("Invalid MFA code.", status_code=400)
    user.mfa_enabled = False
    user.mfa_secret = None
    await _revoke_all_refresh_tokens(db, user.id)
    await _audit(db, event_type="mfa.disabled", user_id=user.id, payload={})
    await db.commit()
    return {"ok": True, "mfa_enabled": False}


async def list_membership_options(db: AsyncSession, *, user_id: str) -> list[MembershipOption]:
    user = await _load_user_by_id(db, user_id)
    if not user:
        return []
    options: list[MembershipOption] = []
    for membership in user.memberships:
        if membership.status != MembershipStatus.active:
            continue
        workplace = membership.workplace
        # Hide unpaid / inactive sites so the switcher cannot offer a 403 path.
        if workplace is not None and workplace.status != WorkplaceStatus.active:
            continue
        department = membership.department
        options.append(
            MembershipOption(
                membership_id=membership.id,
                workplace_id=membership.workplace_id,
                workplace_name=workplace.display_name if workplace else membership.workplace_id,
                workplace_type=(
                    workplace.type.value if workplace else "clinic"  # type: ignore[arg-type]
                ),
                department_id=membership.department_id,
                department_name=department.name if department else None,
                roles=list(membership.roles),  # type: ignore[arg-type]
                status=membership.status.value,
                workplace_status=workplace.status.value if workplace else "inactive",  # type: ignore[arg-type]
            )
        )
    return options


async def list_my_workplaces(db: AsyncSession, *, user_id: str) -> list[WorkplaceOut]:
    user = await _load_user_by_id(db, user_id)
    if not user:
        return []
    seen: set[str] = set()
    out: list[WorkplaceOut] = []
    for membership in user.memberships:
        if membership.status != MembershipStatus.active:
            continue
        wp = membership.workplace
        if not wp or wp.id in seen:
            continue
        # Match membership switcher: unpaid / inactive sites stay hidden.
        if wp.status != WorkplaceStatus.active:
            continue
        seen.add(wp.id)
        out.append(
            WorkplaceOut(
                id=wp.id,
                tenant_id=wp.tenant_id,
                parent_id=wp.parent_id,
                type=wp.type.value,  # type: ignore[arg-type]
                legal_name=wp.legal_name,
                display_name=wp.display_name,
                status=wp.status.value,  # type: ignore[arg-type]
                timezone=wp.timezone,
                default_language=wp.default_language.value,  # type: ignore[arg-type]
                address=wp.address,
                contact_email=wp.contact_email,
                plan=wp.plan.value,  # type: ignore[arg-type]
                onboarded_at=wp.onboarded_at,
            )
        )
    return out


async def list_my_departments(
    db: AsyncSession,
    *,
    workplace_id: str,
    department_id: str | None = None,
    roles: list[str] | None = None,
) -> list[DepartmentOut]:
    """Site-wide admin/owner (no membership department) see all departments.

    Memberships with department_id only see that department.
    """
    result = await db.execute(
        select(Department).where(
            Department.workplace_id == workplace_id,
            Department.status == WorkplaceStatus.active,
        )
    )
    out = [
        DepartmentOut(
            id=item.id,
            workplace_id=item.workplace_id,
            name=item.name,
            code=item.code,
            status=item.status.value,  # type: ignore[arg-type]
        )
        for item in result.scalars().all()
    ]
    role_set = {str(role).lower() for role in (roles or [])}
    if "owner" in role_set:
        return out
    if department_id:
        return [item for item in out if item.id == department_id]
    return out


async def send_otp(*, phone: str, ip_address: str | None = None) -> dict:
    """Signup / generic phone verification OTP via sms.ir."""
    result = await _store_and_send_otp(
        phone=phone,
        purpose="verify",
        ip_address=ip_address,
    )
    return result


async def verify_otp(*, phone: str, code: str) -> None:
    normalized = await _consume_otp(phone=phone, code=code, purpose="verify")
    await set_json(
        f"otp_verified:{normalized}",
        {"phone": normalized, "verified_at": datetime.now(UTC).isoformat()},
        ttl_seconds=1800,
    )


async def send_login_otp(
    db: AsyncSession,
    *,
    phone: str,
    ip_address: str | None = None,
) -> dict:
    """Login OTP by phone for existing active accounts."""
    user = await _load_user_by_phone(db, phone)
    if not user or user.status != MembershipStatus.active:
        raise AuthError("No active account found for this phone.", status_code=404)
    result = await _store_and_send_otp(
        phone=phone,
        purpose="login",
        ip_address=ip_address,
    )
    return result


async def login_with_otp(
    db: AsyncSession,
    *,
    phone: str,
    code: str,
    membership_id: str | None = None,
    mfa_code: str | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> TokenPair:
    # Peek OTP first so a failed MFA step does not burn the SMS code.
    normalized = await _verify_otp(phone=phone, code=code, purpose="login", consume=False)
    user = await _load_user_by_phone(db, normalized)
    if not user or user.status != MembershipStatus.active:
        raise AuthError("Account is not active.", status_code=403)
    if user.mfa_enabled:
        if not mfa_code or not user.mfa_secret or not verify_totp(user.mfa_secret, mfa_code):
            await _audit(
                db,
                event_type="login.mfa_failed",
                user_id=user.id,
                payload={"via": "otp"},
                ip_address=ip_address,
            )
            await db.commit()
            raise AuthError("MFA code required or invalid.", status_code=401)
    await _consume_otp(phone=phone, code=code, purpose="login")
    membership = _pick_membership(user, membership_id)
    tokens = await _issue_tokens(
        db,
        user=user,
        membership=membership,
        user_agent=user_agent,
        ip_address=ip_address,
    )
    await _audit(
        db,
        event_type="login.otp_succeeded",
        user_id=user.id,
        payload={"membership_id": membership.id},
        ip_address=ip_address,
    )
    await db.commit()
    return tokens


async def create_invite(
    db: AsyncSession,
    *,
    user_id: str,
    membership_id: str,
) -> str:
    token = new_opaque_token()
    db.add(
        Invite(
            id=new_id("inv"),
            user_id=user_id,
            membership_id=membership_id,
            token_hash=hash_token(token),
            expires_at=datetime.now(UTC)
            + timedelta(seconds=settings.invite_token_ttl_seconds),
        )
    )
    await db.commit()
    return token


async def send_invite_sms(
    *,
    phone: str,
    invite_token: str,
    invite_url: str | None = None,
) -> dict:
    if invite_url:
        link = invite_url
    else:
        origins = settings.cors_origin_list
        path = f"/invite?token={invite_token}"
        link = f"{origins[0].rstrip('/')}{path}" if origins else path
    message = f"TebNote invite: {link}"
    try:
        result = await sms_client.send_text(phone=phone, message=message)
    except SmsError as exc:
        raise AuthError(exc.message, status_code=exc.status_code) from exc
    await publish_auth_event(
        "invite.sms_sent",
        {"phone": _normalize_phone(phone), "sent": result.get("sent")},
    )
    return {"ok": True, "sms_sent": bool(result.get("sent"))}


def list_plans() -> list[PlanOut]:
    return [
        PlanOut(
            id=plan["id"],
            name=plan["name"],
            name_key=plan["name_key"],  # type: ignore[arg-type]
            price_monthly_usd=plan["price_monthly_usd"],
            price_monthly_rial=int(plan.get("price_monthly_rial") or 0),
            user_limit=plan["user_limit"],
            department_limit=plan["department_limit"],
            template_limit=plan["template_limit"],
            storage_gb=plan["storage_gb"],
            featured=bool(plan.get("featured")),
        )
        for plan in PUBLIC_PLANS
    ]


async def _require_verified_phone(phone: str) -> str:
    normalized = _normalize_phone(phone)
    verified = await get_json(f"otp_verified:{normalized}")
    if not verified:
        raise AuthError("Phone is not verified. Complete SMS OTP first.", status_code=400)
    return normalized


async def _resume_unpaid_signup(
    db: AsyncSession,
    *,
    user: User,
    plan_id: str,
    ip_address: str | None = None,
) -> SignupRegisterResponse | None:
    """Re-issue checkout when the same phone retries Pay before completing payment."""
    result = await db.execute(
        select(SignupRequest)
        .where(
            SignupRequest.user_id == user.id,
            SignupRequest.payment_status == SignupPaymentStatus.awaiting_payment,
        )
        .order_by(SignupRequest.created_at.desc())
    )
    signup = result.scalars().first()
    if signup is None:
        return None

    plan = get_plan(plan_id) or get_plan(signup.plan.value if signup.plan else "starter")
    if plan is None:
        return None
    effective_plan_id = str(plan["id"])
    amount_rial = plan_amount_rial(effective_plan_id)
    checkout_id = signup.checkout_id or new_id("chk")
    signup.checkout_id = checkout_id
    if is_plan_id(effective_plan_id):
        signup.plan = SitePlan(effective_plan_id)

    try:
        zp = await zarinpal_client.request_payment(
            amount_rial=amount_rial,
            description=f"TebNote {effective_plan_id} signup — {signup.organization}",
            callback_url=settings.zarinpal_signup_callback_url,
            email=signup.email,
            mobile=signup.phone,
            metadata={
                "signup_id": signup.id,
                "checkout_id": checkout_id,
                "plan": effective_plan_id,
            },
        )
    except ZarinPalError as exc:
        raise AuthError(exc.message, status_code=exc.status_code) from exc

    authority = str(zp["authority"])
    payment_url = str(zp["payment_url"])
    demo = bool(zp.get("demo"))
    await set_json(
        f"checkout:{checkout_id}",
        {
            "signup_id": signup.id,
            "plan_id": effective_plan_id,
            "amount_usd": plan["price_monthly_usd"],
            "amount_rial": amount_rial,
            "email": signup.email,
            "authority": authority,
            "payment_url": payment_url,
            "demo": demo,
            "verified": False,
        },
        ttl_seconds=60 * 60 * 24,
    )
    await set_json(
        f"checkout_authority:{authority}",
        {"checkout_id": checkout_id, "signup_id": signup.id},
        ttl_seconds=60 * 60 * 24,
    )
    await _audit(
        db,
        event_type="signup.checkout_resumed",
        user_id=user.id,
        payload={
            "signup_id": signup.id,
            "checkout_id": checkout_id,
            "plan_id": effective_plan_id,
            "authority": authority,
            "demo": demo,
        },
        ip_address=ip_address,
    )
    await db.commit()
    return SignupRegisterResponse(
        signup_id=signup.id,
        payment_status="awaiting_payment",
        user_id=user.id,
        workplace_id=signup.workplace_id or "",
        checkout=CheckoutSession(
            checkout_id=checkout_id,
            client_secret=f"sms_checkout_{checkout_id}",
            amount_usd=plan["price_monthly_usd"],
            amount_rial=amount_rial,
            plan_id=effective_plan_id,  # type: ignore[arg-type]
            payment_url=payment_url,
            authority=authority,
            demo=demo,
        ),
    )


async def signup_register(
    db: AsyncSession,
    *,
    full_name: str,
    medical_council_number: str,
    email: str | None,
    phone: str,
    password: str | None,
    organization: str,
    org_type: str,
    plan_id: str,
    city: str | None = None,
    country: str | None = None,
    accepted_terms: bool = False,
    preferred_language: str = "en",
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> SignupRegisterResponse:
    if not accepted_terms:
        raise AuthError("You must accept the Terms and Conditions to sign up.", status_code=400)
    effective_password = password or _signup_fallback_password()
    if len(effective_password) < settings.password_min_length:
        raise AuthError(
            f"Password must be at least {settings.password_min_length} characters.",
            status_code=400,
        )
    if not is_plan_id(plan_id):
        raise AuthError("Invalid plan.", status_code=400)
    plan = get_plan(plan_id)
    assert plan is not None

    normalized_phone = await _require_verified_phone(phone)
    normalized_medical_council_number = _normalize_medical_council_number(medical_council_number)
    if len(normalized_medical_council_number) < 3:
        raise AuthError("Medical council number is required.", status_code=400)
    provided_email = _normalize_email(str(email)) if email and str(email).strip() else None
    if provided_email and _is_synthetic_account_email(provided_email):
        provided_email = None
    normalized_email = provided_email or _signup_fallback_email(phone=normalized_phone)

    if await _load_user_by_email(db, normalized_email):
        normalized_email = _signup_fallback_email(
            phone=f"{normalized_phone}-{new_opaque_token()[:6]}",
        )
        if await _load_user_by_email(db, normalized_email):
            raise AuthError("Could not allocate a unique account identity.", status_code=409)
    existing_phone_user = await _load_user_by_phone(db, normalized_phone)
    if existing_phone_user:
        resumed = await _resume_unpaid_signup(
            db,
            user=existing_phone_user,
            plan_id=plan_id,
            ip_address=ip_address,
        )
        if resumed is not None:
            return resumed
        raise AuthError("That phone is already in use.", status_code=409)

    wp_type = WorkplaceType.hospital if org_type == "hospital" else WorkplaceType.clinic
    lang = Language.fa if preferred_language == "fa" else Language.en
    site_plan = SitePlan(plan_id)

    tenant_id = new_id("tenant")
    workplace_id = new_id("wp")
    user_id = new_id("user")
    membership_id = new_id("mem")
    signup_id = new_id("signup")
    checkout_id = new_id("chk")

    db.add(
        Tenant(
            id=tenant_id,
            name=organization.strip(),
            region=(country or "ir").lower()[:32],
        )
    )
    db.add(
        Workplace(
            id=workplace_id,
            tenant_id=tenant_id,
            type=wp_type,
            legal_name=organization.strip(),
            display_name=organization.strip(),
            status=WorkplaceStatus.inactive,  # activated after payment
            timezone="Asia/Tehran",
            default_language=lang,
            # Never store synthetic login placeholders as site contact email.
            contact_email=provided_email,
            plan=site_plan,
            onboarded_at=datetime.now(UTC),
            address=", ".join([p for p in [city, country] if p]) or None,
        )
    )
    db.add(
        User(
            id=user_id,
            email=normalized_email,
            phone=normalized_phone,
            medical_council_number=normalized_medical_council_number,
            display_name=full_name.strip(),
            preferred_language=lang,
            status=MembershipStatus.active,
            password_hash=hash_password(effective_password),
        )
    )
    db.add(
        Membership(
            id=membership_id,
            user_id=user_id,
            workplace_id=workplace_id,
            roles=["admin"],
            status=MembershipStatus.active,
            start_date=date.today(),
        )
    )
    # Ensure parents exist before signup_requests FK insert.
    await db.flush()

    db.add(
        SignupRequest(
            id=signup_id,
            full_name=full_name.strip(),
            medical_council_number=normalized_medical_council_number,
            email=normalized_email,
            phone=normalized_phone,
            organization=organization.strip(),
            org_type=org_type,
            city=city,
            country=country,
            accepted_terms=True,
            plan=site_plan,
            payment_status=SignupPaymentStatus.awaiting_payment,
            checkout_id=checkout_id,
            user_id=user_id,
            workplace_id=workplace_id,
            membership_id=membership_id,
        )
    )

    amount_rial = plan_amount_rial(plan_id)
    try:
        zp = await zarinpal_client.request_payment(
            amount_rial=amount_rial,
            description=f"TebNote {plan_id} signup — {organization.strip()}",
            callback_url=settings.zarinpal_signup_callback_url,
            email=normalized_email,
            mobile=normalized_phone,
            metadata={"signup_id": signup_id, "checkout_id": checkout_id, "plan": plan_id},
        )
    except ZarinPalError as exc:
        raise AuthError(exc.message, status_code=exc.status_code) from exc

    authority = str(zp["authority"])
    payment_url = str(zp["payment_url"])
    demo = bool(zp.get("demo"))

    await set_json(
        f"checkout:{checkout_id}",
        {
            "signup_id": signup_id,
            "plan_id": plan_id,
            "amount_usd": plan["price_monthly_usd"],
            "amount_rial": amount_rial,
            "email": normalized_email,
            "authority": authority,
            "payment_url": payment_url,
            "demo": demo,
            "verified": False,
        },
        ttl_seconds=60 * 60 * 24,
    )
    await set_json(
        f"checkout_authority:{authority}",
        {"checkout_id": checkout_id, "signup_id": signup_id},
        ttl_seconds=60 * 60 * 24,
    )
    await delete_key(f"otp_verified:{normalized_phone}")

    await _audit(
        db,
        event_type="signup.registered",
        user_id=user_id,
        payload={
            "signup_id": signup_id,
            "plan_id": plan_id,
            "workplace_id": workplace_id,
            "authority": authority,
            "demo": demo,
        },
        ip_address=ip_address,
    )
    await db.commit()
    _ = user_agent

    return SignupRegisterResponse(
        signup_id=signup_id,
        payment_status="awaiting_payment",
        user_id=user_id,
        workplace_id=workplace_id,
        checkout=CheckoutSession(
            checkout_id=checkout_id,
            client_secret=f"sms_checkout_{checkout_id}",
            amount_usd=plan["price_monthly_usd"],
            amount_rial=amount_rial,
            plan_id=plan_id,  # type: ignore[arg-type]
            payment_url=payment_url,
            authority=authority,
            demo=demo,
        ),
    )


async def _activate_paid_signup(
    db: AsyncSession,
    *,
    signup: SignupRequest,
    checkout_id: str,
    authority: str | None,
    ip_address: str | None = None,
    user_agent: str | None = None,
    issue_tokens: bool = True,
) -> TokenPair | None:
    workplace = await db.get(Workplace, signup.workplace_id)
    if workplace:
        workplace.status = WorkplaceStatus.active
        workplace.subscription_status = "active"
        workplace.subscription_last_payment_at = datetime.now(UTC)
        if workplace.subscription_period_ends_at is None:
            workplace.subscription_period_ends_at = datetime.now(UTC) + timedelta(days=30)

    signup.payment_status = SignupPaymentStatus.paid
    signup.paid_at = datetime.now(UTC)
    await delete_key(f"checkout:{checkout_id}")
    if authority:
        await delete_key(f"checkout_authority:{authority}")

    user = await _load_user_by_id(db, signup.user_id or "")
    if not user:
        raise AuthError("Signup user missing.", status_code=500)
    membership = _pick_membership(user, signup.membership_id)

    tokens = None
    if issue_tokens:
        tokens = await _issue_tokens(
            db,
            user=user,
            membership=membership,
            ip_address=ip_address,
            user_agent=user_agent,
        )
    await _audit(
        db,
        event_type="signup.paid",
        user_id=user.id,
        payload={
            "signup_id": signup.id,
            "checkout_id": checkout_id,
            "authority": authority,
        },
        ip_address=ip_address,
    )
    await db.commit()
    return tokens


async def signup_confirm_payment(
    db: AsyncSession,
    *,
    signup_id: str,
    checkout_id: str,
    authority: str | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> TokenPair:
    result = await db.execute(select(SignupRequest).where(SignupRequest.id == signup_id))
    signup = result.scalar_one_or_none()
    if not signup:
        raise AuthError("Signup not found.", status_code=404)
    if signup.checkout_id != checkout_id:
        raise AuthError("Invalid checkout session.", status_code=400)
    if signup.payment_status == SignupPaymentStatus.paid:
        # Idempotent — just issue session.
        user = await _load_user_by_id(db, signup.user_id or "")
        if not user:
            raise AuthError("Signup user missing.", status_code=500)
        membership = _pick_membership(user, signup.membership_id)
        tokens = await _issue_tokens(
            db, user=user, membership=membership, ip_address=ip_address, user_agent=user_agent
        )
        await db.commit()
        return tokens

    checkout = await get_json(f"checkout:{checkout_id}")
    if not checkout or checkout.get("signup_id") != signup_id:
        raise AuthError("Checkout expired or invalid.", status_code=400)

    stored_authority = authority or checkout.get("authority")
    if not stored_authority:
        raise AuthError("Missing payment authority.", status_code=400)
    if checkout.get("authority") and stored_authority != checkout.get("authority"):
        raise AuthError("Payment authority mismatch.", status_code=400)

    amount_rial = int(checkout.get("amount_rial") or plan_amount_rial(checkout.get("plan_id") or "starter"))
    try:
        verified = await zarinpal_client.verify_payment(
            authority=str(stored_authority),
            amount_rial=amount_rial,
        )
    except ZarinPalError as exc:
        raise AuthError(exc.message, status_code=exc.status_code) from exc
    if not verified.get("ok"):
        raise AuthError("Payment verification failed.", status_code=400)

    tokens = await _activate_paid_signup(
        db,
        signup=signup,
        checkout_id=checkout_id,
        authority=str(stored_authority),
        ip_address=ip_address,
        user_agent=user_agent,
        issue_tokens=True,
    )
    assert tokens is not None
    return tokens


async def signup_zarinpal_callback(
    db: AsyncSession,
    *,
    authority: str,
    gateway_status: str | None = "OK",
) -> dict:
    """Browser return from ZarinPal after signup checkout."""
    mapping = await get_json(f"checkout_authority:{authority}")
    if not mapping:
        raise AuthError("Unknown payment authority.", status_code=404)
    checkout_id = str(mapping["checkout_id"])
    signup_id = str(mapping["signup_id"])

    result = await db.execute(select(SignupRequest).where(SignupRequest.id == signup_id))
    signup = result.scalar_one_or_none()
    if not signup:
        raise AuthError("Signup not found.", status_code=404)

    if signup.payment_status == SignupPaymentStatus.paid:
        return {
            "ok": True,
            "signup_id": signup_id,
            "checkout_id": checkout_id,
            "demo": authority.startswith("DEMO"),
            "already_paid": True,
        }

    if gateway_status and gateway_status.upper() == "NOK":
        raise AuthError("Payment canceled by user.", status_code=400)

    checkout = await get_json(f"checkout:{checkout_id}")
    if not checkout or checkout.get("signup_id") != signup_id:
        raise AuthError("Checkout expired or invalid.", status_code=400)

    amount_rial = int(checkout.get("amount_rial") or plan_amount_rial(checkout.get("plan_id") or "starter"))
    try:
        verified = await zarinpal_client.verify_payment(
            authority=authority,
            amount_rial=amount_rial,
        )
    except ZarinPalError as exc:
        raise AuthError(exc.message, status_code=exc.status_code) from exc

    await _activate_paid_signup(
        db,
        signup=signup,
        checkout_id=checkout_id,
        authority=authority,
        issue_tokens=False,
    )
    return {
        "ok": True,
        "signup_id": signup_id,
        "checkout_id": checkout_id,
        "ref_id": verified.get("ref_id"),
        "demo": bool(verified.get("demo")),
        "already_paid": False,
    }


def _signup_out(item: SignupRequest) -> SignupOut:
    return SignupOut(
        id=item.id,
        full_name=item.full_name,
        medical_council_number=item.medical_council_number,
        email=item.email,
        phone=item.phone,
        organization=item.organization,
        org_type=item.org_type,
        city=item.city,
        country=item.country,
        accepted_terms=bool(item.accepted_terms),
        plan=item.plan.value,  # type: ignore[arg-type]
        payment_status=item.payment_status.value,  # type: ignore[arg-type]
        checkout_id=item.checkout_id,
        user_id=item.user_id,
        workplace_id=item.workplace_id,
        paid_at=item.paid_at,
        created_at=item.created_at,
    )


async def list_signups_for_owner(db: AsyncSession, *, user_id: str) -> list[SignupOut]:
    user = await _load_user_by_id(db, user_id)
    if not user:
        raise AuthError("Not authenticated.", status_code=401)
    is_owner = any(
        m.status == MembershipStatus.active and "owner" in (m.roles or [])
        for m in user.memberships
    )
    if not is_owner:
        raise AuthError("Only the platform Owner can view signups.", status_code=403)
    result = await db.execute(
        select(SignupRequest).order_by(SignupRequest.created_at.desc())
    )
    return [_signup_out(item) for item in result.scalars().all()]