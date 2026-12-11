"""Owner MCP identity is never a seller identity or Django session credential."""
import hashlib
import re
import secrets
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib.auth import get_user_model, SESSION_KEY, HASH_SESSION_KEY, BACKEND_SESSION_KEY
from django.contrib.sessions.models import Session
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from guard.email_pin import SESSION_OWNER_VERIFIED, owner_admin_verified
from guard.models import OwnerMCPGrant, OwnerMCPAudit

RESOURCE = "http://127.0.0.1:8100/mcp"
SCOPE = "nosale:owner:diagnostics"
PROPOSAL_SCOPE = "nosale:owner:propose"
TTL = timedelta(minutes=10)
STEPUP_AGE = 300
MAX_CALLS = 60
TOOLS = frozenset({"owner_system_status", "owner_queue_status", "owner_api_economy",
                   "owner_billing_status", "owner_release_readiness", "owner_event_summary",
                   "owner_runtime_evidence"})
TOKEN = re.compile(r"nso1_[A-Za-z0-9_-]{64}\Z")


class OwnerAccessDenied(PermissionError):
    pass


def enabled():
    return (getattr(settings, "NOSALE_OWNER_MCP_READY", False)
            and settings.SAAS_PIN_AUTH_ENABLED
            and settings.SESSION_ENGINE == "django.contrib.sessions.backends.db")


def proposals_enabled():
    return enabled() and getattr(settings, "NOSALE_OWNER_MCP_ACTIONS_READY", False)


def _owner(user):
    return bool(user and user.is_authenticated and user.is_active and user.is_staff and user.is_superuser)


def _stepup(data, user_id, now, fresh=False):
    grant = data.get(SESSION_OWNER_VERIFIED)
    if not isinstance(grant, dict):
        return False
    checked = grant.get("verified_at")
    until = grant.get("valid_until")
    timestamp = now.timestamp()
    return (type(grant.get("user_id")) is int and grant["user_id"] == user_id
            and type(checked) in (int, float) and type(until) in (int, float)
            and checked <= timestamp < until
            and (not fresh or timestamp-checked <= STEPUP_AGE))


def can_issue(request):
    return bool(enabled() and _owner(request.user) and owner_admin_verified(request)
                and request.session.session_key
                and _stepup(request.session, request.user.pk, timezone.now(), fresh=True))


def _digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def issue(request, *, allow_proposals=False):
    if type(allow_proposals) is not bool or (allow_proposals and not proposals_enabled()):
        raise OwnerAccessDenied("Proposal scope unavailable")
    if not can_issue(request):
        raise OwnerAccessDenied("Fresh owner email verification required")
    with transaction.atomic():
        owner = get_user_model().objects.select_for_update().get(pk=request.user.pk)
        now = timezone.now()
        if not _owner(owner):
            raise OwnerAccessDenied("Owner access required")
        session = Session.objects.filter(session_key=request.session.session_key, expire_date__gt=now).first()
        if session is None or not _session_valid(session, owner, now, fresh=True):
            raise OwnerAccessDenied("Owner session unavailable")
        # Only one active credential; rotate explicitly and retain audit.
        for grant in OwnerMCPGrant.objects.select_for_update().filter(owner=owner, revoked_at__isnull=True, expires_at__gt=now):
            grant.revoked_at = now
            grant.save(update_fields=["revoked_at"])
            OwnerMCPAudit.objects.create(grant=grant, action="rotate")
        token = "nso1_" + secrets.token_urlsafe(48)
        expiry = min(now+TTL, session.expire_date,
                     datetime.fromtimestamp(session.get_decoded()[SESSION_OWNER_VERIFIED]["valid_until"], tz=now.tzinfo))
        grant = OwnerMCPGrant.objects.create(owner=owner, session=session, token_digest=_digest(token), expires_at=expiry,
                                              allow_proposals=allow_proposals)
        OwnerMCPAudit.objects.create(grant=grant, action="issue")
        return token, expiry


def _session_valid(session, owner, now, fresh=False):
    if not session or session.expire_date <= now:
        return False
    data = session.get_decoded()
    return (data.get(SESSION_KEY) == str(owner.pk)
            and data.get(BACKEND_SESSION_KEY) in settings.AUTHENTICATION_BACKENDS
            and isinstance(data.get(HASH_SESSION_KEY), str)
            and constant_time_compare(data[HASH_SESSION_KEY], owner.get_session_auth_hash())
            and _stepup(data, owner.pk, now, fresh=fresh))


def revoke(request):
    if not _owner(request.user) or not owner_admin_verified(request):
        raise OwnerAccessDenied("Owner access required")
    with transaction.atomic():
        owner = get_user_model().objects.select_for_update().get(pk=request.user.pk)
        if not _owner(owner):
            raise OwnerAccessDenied("Owner access required")
        now = timezone.now()
        for grant in OwnerMCPGrant.objects.select_for_update().filter(owner=owner, revoked_at__isnull=True, expires_at__gt=now):
            grant.revoked_at = now
            grant.save(update_fields=["revoked_at"])
            OwnerMCPAudit.objects.create(grant=grant, action="revoke")


def _grant(raw, lock=False):
    if not enabled() or not isinstance(raw, str) or len(raw) != 69 or not TOKEN.fullmatch(raw):
        raise OwnerAccessDenied("Owner MCP access denied")
    now = timezone.now()
    qs = OwnerMCPGrant.objects
    if lock:
        qs = qs.select_for_update()
    grant = qs.filter(token_digest=_digest(raw), revoked_at__isnull=True, expires_at__gt=now).first()
    if grant is None or grant.calls >= MAX_CALLS:
        raise OwnerAccessDenied("Owner MCP access denied")
    owner = get_user_model().objects.filter(pk=grant.owner_id).first()
    session = Session.objects.filter(pk=grant.session_id).first() if grant.session_id else None
    if not _owner(owner) or not _session_valid(session, owner, now):
        raise OwnerAccessDenied("Owner MCP access denied")
    return grant


def verify(raw):
    try:
        grant = _grant(raw)
        return {"owner_id": grant.owner_id, "grant_id": grant.pk,
                "expires_at": int(grant.expires_at.timestamp()),
                "allow_proposals": bool(grant.allow_proposals and proposals_enabled())}
    except OwnerAccessDenied:
        return None


def authorize_call(raw, tool):
    if tool not in TOOLS:
        raise OwnerAccessDenied("Tool unavailable")
    with transaction.atomic():
        grant = _grant(raw, lock=True)
        grant.calls += 1
        grant.save(update_fields=["calls"])
        return OwnerMCPAudit.objects.create(grant=grant, action=tool).pk
