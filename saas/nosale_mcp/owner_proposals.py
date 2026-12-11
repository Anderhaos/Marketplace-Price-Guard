"""MCP can prepare fixed notification proposals; only web owner can apply."""
from datetime import timedelta
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.db import transaction
from django.utils import timezone

from billing.models import OwnerOperationsSettings
from billing.owner_console import _audit
from guard.email_pin import owner_admin_verified
from guard.models import OwnerMCPAudit, OwnerMCPGrant, OwnerMCPProposal
from .owner_auth import (_grant, _owner, _session_valid, can_issue, proposals_enabled,
                         OwnerAccessDenied)

LABELS = {
    "push_delivery_enabled": "Отправка Web Push",
    "daily_digests_enabled": "Ежедневные сводки Push",
    "instant_events_enabled": "Мгновенные события Push",
}
TTL = timedelta(minutes=5)


class ProposalInvalid(ValueError):
    pass


def _uuid(raw):
    if not isinstance(raw, str) or len(raw) != 36:
        raise ProposalInvalid("Canonical UUID4 required")
    try:
        value = UUID(raw)
    except ValueError as exc:
        raise ProposalInvalid("Canonical UUID4 required") from exc
    if value.version != 4 or str(value) != raw:
        raise ProposalInvalid("Canonical UUID4 required")
    return value


def _status(proposal, now):
    if proposal.status != "pending":
        return proposal.status
    grant = proposal.grant
    if (proposal.expires_at <= now or grant.expires_at <= now
            or grant.revoked_at is not None or not grant.session_id):
        return "expired"
    return "pending"


def _public(proposal, now):
    return {"id":str(proposal.pk), "setting":proposal.setting,
        "label":LABELS.get(proposal.setting, "Unknown setting"),
        "before":proposal.before,"after":proposal.after,
        "status":_status(proposal, now),"expires_at":proposal.expires_at.isoformat(),
        "confirmation_required":True}


def propose(raw, setting, value, request_id):
    if not proposals_enabled():
        raise OwnerAccessDenied("Owner proposals unavailable")
    if type(setting) is not str or setting not in LABELS or type(value) is not bool:
        raise ProposalInvalid("Unsupported notification setting")
    key = _uuid(request_id)
    with transaction.atomic():
        grant = _grant(raw, lock=True)
        if not grant.allow_proposals:
            raise OwnerAccessDenied("Owner proposal scope required")
        now=timezone.now()
        existing=OwnerMCPProposal.objects.filter(grant=grant,request_id=key).first()
        if existing and (existing.setting != setting or existing.after is not value):
            raise ProposalInvalid("Request ID already used")
        if not existing:
            policy=OwnerOperationsSettings.objects.select_for_update().filter(pk=1).first()
            if policy is None:
                raise ProposalInvalid("Notification policy unavailable")
            before=getattr(policy,setting)
            if before is value:
                raise ProposalInvalid("Setting already has requested value")
            if OwnerMCPProposal.objects.filter(grant=grant,setting=setting,status="pending",expires_at__gt=now).exists():
                raise ProposalInvalid("Cancel or resolve the existing proposal first")
            existing=OwnerMCPProposal.objects.create(id=uuid4(),grant=grant,request_id=key,
                setting=setting,before=before,after=value,policy_revision=policy.updated_at,
                expires_at=min(now+TTL,grant.expires_at))
        grant.calls += 1
        grant.save(update_fields=["calls"])
        OwnerMCPAudit.objects.create(grant=grant,action="owner_propose_notification_policy",outcome="success")
        return _public(existing,now)


def resolve(request, raw_id, *, approve, confirmed=False):
    """No MCP endpoint calls this. Browser caller must be CSRF protected."""
    key=_uuid(raw_id)
    if not _owner(request.user) or not owner_admin_verified(request):
        raise OwnerAccessDenied("Owner access required")
    if approve and (confirmed is not True or not proposals_enabled() or not can_issue(request)):
        raise OwnerAccessDenied("Fresh explicit owner confirmation required")
    with transaction.atomic():
        owner=get_user_model().objects.select_for_update().filter(pk=request.user.pk).first()
        if not _owner(owner):
            raise OwnerAccessDenied("Owner access required")
        # Global order owner -> grant -> proposal -> policy, matching grant rotation.
        grant_id=OwnerMCPProposal.objects.filter(pk=key,grant__owner=owner).values_list("grant_id",flat=True).first()
        if grant_id is None:
            raise OwnerAccessDenied("Proposal unavailable")
        grant=OwnerMCPGrant.objects.select_for_update().get(pk=grant_id)
        proposal=OwnerMCPProposal.objects.select_for_update().get(pk=key,grant=grant)
        now=timezone.now()
        if proposal.status!="pending":
            return proposal.status
        if not approve:
            status="cancelled"
        else:
            session=Session.objects.filter(pk=grant.session_id).first() if grant.session_id else None
            if (not grant.allow_proposals or grant.revoked_at is not None or grant.expires_at<=now
                    or proposal.expires_at<=now or request.session.session_key!=grant.session_id
                    or not _session_valid(session,owner,now,fresh=True)):
                raise OwnerAccessDenied("Proposal session or grant expired")
            if proposal.setting not in LABELS:
                raise ProposalInvalid("Unsupported notification setting")
            policy=OwnerOperationsSettings.objects.select_for_update().filter(pk=1).first()
            if (policy is None or policy.updated_at!=proposal.policy_revision
                    or getattr(policy,proposal.setting)!=proposal.before):
                status="stale"
            else:
                # A concurrent direct edit cannot be overwritten by this proposal.
                updated=OwnerOperationsSettings.objects.filter(pk=1,updated_at=proposal.policy_revision,
                    **{proposal.setting:proposal.before}).update(**{proposal.setting:proposal.after,"updated_at":now})
                if updated!=1:
                    status="stale"
                else:
                    policy.refresh_from_db()
                    _audit(request,policy,"Owner MCP: подтверждено изменение " + proposal.setting)
                    status="applied"
        proposal.status=status
        proposal.resolved_at=now
        proposal.save(update_fields=["status","resolved_at"])
        OwnerMCPAudit.objects.create(grant=grant,action="owner_proposal_"+status,outcome="success")
        return status


def recent_for_owner(owner_id):
    now=timezone.now()
    rows=OwnerMCPProposal.objects.filter(grant__owner_id=owner_id).select_related("grant").order_by("-created_at","-pk")[:20]
    labels={"pending":"Ожидает подтверждения","applied":"Настройка сохранена",
        "cancelled":"Отменено","stale":"Устарело","expired":"Истёк срок"}
    out=[]
    for row in rows:
        item=_public(row,now)
        item["status_label"]=labels.get(item["status"],"Недоступно")
        item["pending"]=item["status"]=="pending"
        item["expires_at"]=row.expires_at
        out.append(item)
    return out
