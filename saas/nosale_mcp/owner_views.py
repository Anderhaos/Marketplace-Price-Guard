from django.conf import settings
from django.http import HttpResponseForbidden, Http404
from django.shortcuts import render, redirect
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from django.utils import timezone
from billing.owner_console import NAV
from guard.models import OwnerMCPGrant
from .owner_auth import can_issue, issue, revoke, enabled, OwnerAccessDenied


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
                token,expiry=issue(request)
            elif request.POST.get("action")=="revoke":
                revoke(request)
                return redirect("nosale_owner_mcp")
            else:
                return HttpResponseForbidden("Unsupported action")
        except OwnerAccessDenied:
            return HttpResponseForbidden("Fresh owner verification required")
    active=OwnerMCPGrant.objects.filter(owner=user,revoked_at__isnull=True,
        expires_at__gt=timezone.now(),session__isnull=False).count()
    return render(request,"admin/owner_mcp_access.html",{"nav":NAV,"current":"owner-mcp",
        "configured":enabled(),"fresh":can_issue(request),"active":active,
        "token":token,"expiry":expiry})
