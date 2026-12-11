from django.conf import settings
from django.http import HttpResponseForbidden, Http404, HttpResponseBadRequest
from django.shortcuts import render, redirect
from django.contrib import messages
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from django.utils import timezone
from billing.owner_console import NAV
from guard.models import OwnerMCPGrant
from .owner_auth import can_issue, issue, revoke, enabled, proposals_enabled, OwnerAccessDenied
from .owner_proposals import resolve, recent_for_owner, ProposalInvalid


@never_cache
@require_http_methods(["GET","POST"])
def owner_mcp_access(request):
    user=request.user
    if not (user.is_authenticated and user.is_active and user.is_staff and user.is_superuser):
        return HttpResponseForbidden("Owner only")
    if not settings.NOSALE_OWNER_MCP_READY:
        raise Http404
    from guard.email_pin import owner_admin_verified
    if not owner_admin_verified(request):
        return redirect("nosale_owner_admin_code")
    token=None
    expiry=None
    if request.method=="POST":
        try:
            if request.POST.get("action")=="issue":
                token,expiry=issue(request, allow_proposals=request.POST.get("allow_proposals")=="1")
            elif request.POST.get("action")=="revoke":
                revoke(request)
                return redirect("nosale_owner_mcp")
            elif request.POST.get("action") in ("approve", "cancel"):
                status = resolve(request, request.POST.get("proposal_id",""),
                    approve=request.POST["action"]=="approve", confirmed=request.POST.get("confirmed")=="1")
                if status=="applied":
                    messages.success(request,"Настройка сохранена. Фактическое выполнение фоновых задач проверяется отдельно.")
                elif status=="cancelled":
                    messages.success(request,"Предложение отменено.")
                else:
                    messages.warning(request,"Предложение устарело или уже обработано. Создайте новое при необходимости.")
                return redirect("nosale_owner_mcp")
            else:
                return HttpResponseForbidden("Unsupported action")
        except ProposalInvalid:
            return HttpResponseBadRequest("Invalid proposal or confirmation")
        except OwnerAccessDenied:
            return HttpResponseForbidden("Fresh owner verification required")
    active=OwnerMCPGrant.objects.filter(owner=user,revoked_at__isnull=True,
        expires_at__gt=timezone.now(),session__isnull=False).count()
    return render(request,"admin/owner_mcp_access.html",{"nav":NAV,"current":"owner-mcp",
        "configured":enabled(),"fresh":can_issue(request),"active":active,
        "token":token,"expiry":expiry,"proposals_enabled":proposals_enabled(),
        "proposals":recent_for_owner(user.pk)})
