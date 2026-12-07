from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.conf import settings
from django.urls import path
from django.http import HttpResponseNotAllowed, HttpResponseForbidden
from django.shortcuts import redirect
from django.views.generic import RedirectView

from guard import views, email_pin, promotions_views, finance_views, ozon_views, price_edit_views, price_floor_views, smart_chat_views, smart_voice_views, promo_economics_views, smart_ads_views, smart_analytics_views, smart_fulfillment_views, smart_content_views
from . import legal_views, public_views, feedback_views
from guard.forms import EmailLoginForm
from guard import market_price_views
from push import views as push_views
from billing import views as billing_views
from billing.owner_console import owner_home, owner_section, owner_integrations
from nosale_mcp.owner_views import owner_mcp_access

def owner_admin_permission(request):
    """Owner only. Return explicit 403 for logged-in sellers/staff, not login loops."""
    from django.core.exceptions import PermissionDenied
    if request.user.is_authenticated and not (
        request.user.is_active and request.user.is_superuser
    ):
        raise PermissionDenied("NoSale owner permission required")
    return email_pin.owner_admin_verified(request)


admin.site.has_permission = owner_admin_permission
admin.site.site_header = "NoSale · Панель владельца SaaS"
admin.site.site_title = "NoSale · Управление сервисом"
admin.site.index_title = "Управление NoSale"
admin.site.index_template = "admin/owner_index.html"


def admin_login_gateway(request):
    """Use the rate-limited email/PIN login instead of Django's raw password form.

    A four-digit seller PIN must never be authenticated through an unthrottled
    second form. Legacy deployments retain the standard admin login.
    """
    if not settings.SAAS_PIN_AUTH_ENABLED:
        return admin.site.login(request)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    if request.user.is_authenticated:
        if not (request.user.is_active and request.user.is_superuser):
            return HttpResponseForbidden("Owner access only")
        if not owner_admin_permission(request):
            return redirect("nosale_owner_admin_code")
        return redirect("admin:index")
    return redirect("/login/?next=/admin/")


urlpatterns = [
    path("stores/<int:store_id>/products/<int:nm_id>/market-price/", market_price_views.market_price, name="market_price"),
    path("offer/", legal_views.offer, name="public_offer"),
    path("robots.txt", public_views.robots_txt, name="robots_txt"),
    path("sitemap.xml", public_views.sitemap_xml, name="sitemap_xml"),
    path("privacy/", legal_views.privacy, name="public_privacy"),
    path("consent/", legal_views.consent, name="public_consent"),
    path("contacts/", legal_views.contacts, name="public_contacts"),
    path("feedback/", feedback_views.submit_feedback, name="submit_feedback"),
    path("admin/login/", admin_login_gateway, name="nosale_admin_pin_login"),
    path("admin/code/", email_pin.owner_admin_code, name="nosale_owner_admin_code"),
    path("admin/mcp-access/", admin.site.admin_view(owner_mcp_access), name="nosale_owner_mcp"),
    path("admin/devices/", admin.site.admin_view(email_pin.owner_devices), name="nosale_owner_devices"),
    path("admin/integrations/", admin.site.admin_view(owner_integrations), name="nosale_owner_integrations"),
    path("admin/control/<str:section>/", admin.site.admin_view(owner_section), name="nosale_owner_section"),
    path("admin/", admin.site.admin_view(owner_home), name="nosale_owner_home"),
    path("favicon.ico", RedirectView.as_view(url="/favicon.svg", permanent=False)),
    path("favicon.svg", views.favicon, name="favicon"),
    path("manifest.webmanifest", views.pwa_manifest, name="pwa_manifest"),
    path("sw.js", views.pwa_service_worker, name="pwa_service_worker"),
    path("admin/", admin.site.urls),
    path("", public_views.home_or_dashboard, name="dashboard"),
    path("connect/wb/", views.connect_wb, name="connect_wb"),
    path("ozon/", ozon_views.ozon_dashboard, name="ozon_dashboard"),
    path("connect/ozon/", ozon_views.connect_ozon, name="connect_ozon"),
    path("ozon/refresh/", ozon_views.refresh_ozon, name="ozon_refresh"),
    path("ozon/products/<int:product_id>/", ozon_views.ozon_product_rule, name="ozon_product_rule"),
    path("ozon/products/<int:product_id>/history-data/", ozon_views.ozon_product_history, name="ozon_product_history"),
    path("ozon/products/<int:product_id>/rebase/", ozon_views.ozon_rebase, name="ozon_rebase"),
    path("ozon/floor/<int:product_id>/", ozon_views.set_ozon_floor, name="ozon_floor"),
    path("connect/wb/setup/", views.onboarding_connect, name="onboarding_connect"),
    path("billing/", billing_views.subscription, name="subscription"),
    path("billing/checkout/", billing_views.checkout, name="billing_checkout"),
    path("billing/return/", billing_views.payment_return, name="billing_return"),
    path("billing/tochka/webhook/", billing_views.tochka_webhook, name="tochka_webhook"),

    path("register/", email_pin.registration_entry, name="register"),
    path("auth/code/", email_pin.verify_code, name="auth_code"),
    path("auth/pin/", email_pin.finish_pin, name="auth_pin"),
    path("verify/<uidb64>/<token>/", email_pin.legacy_verify_entry, name="verify"),
    path("login/", email_pin.login_entry, name="login"),
    path("logout/", email_pin.OwnerTrustedLogoutView.as_view(), name="logout"),
    path("password-reset/", email_pin.recovery_entry, name="password_reset"),
    path("password-reset/sent/", auth_views.PasswordResetDoneView.as_view(template_name="guard/message.html", extra_context={"notice": "Письмо для восстановления пароля отправлено."}), name="password_reset_done"),
    path("password-reset/<uidb64>/<token>/", auth_views.PasswordResetConfirmView.as_view(template_name="guard/password_reset_confirm.html", success_url="/login/"), name="password_reset_confirm"),
    path("stores/", views.stores, name="stores"),
    path("stores/select/<int:store_id>/", views.select_store, name="select_store"),
    path("assistant/", views.assistant_chat, name="assistant_chat"),
    path("smart/", smart_chat_views.smart_chat, name="smart_chat"),
    path("smart/analytics/", smart_analytics_views.screen, name="smart_analytics"),
    path("smart/fulfillment/", smart_fulfillment_views.screen, name="smart_fulfillment"),
    path("smart/content/", smart_content_views.screen, name="smart_content"),
    path("smart/ads/", smart_ads_views.screen, name="smart_ads"),
    path("smart/voice/", smart_voice_views.transcribe, name="smart_voice"),
    path("advisor/", views.store_advisor, name="store_advisor"),
    path("promotions/", promotions_views.promotion_audit, name="promotion_audit"),
    path("finance/", finance_views.finance_audit, name="finance_audit"),
    path("promotions/<int:promotion_id>/economics/", promo_economics_views.promo_economics, name="promo_economics"),
    path("settings/", views.settings_view, name="settings"),
    path("products/price-edit/", price_edit_views.price_edit, name="wb_price_edit"),
    path("products/price-edit/status/", price_edit_views.price_edit_status, name="wb_price_edit_status"),
    path("products/<int:nm_id>/floor/", price_floor_views.price_floor, name="wb_price_floor"),
    path("products/<int:nm_id>/", views.product_rule, name="product_rule"),
    path("products/<int:nm_id>/history-data/", views.product_history_data, name="product_history_data"),
    path("history/", views.history, name="history"),
    path("notifications/", views.notifications, name="notifications"),
    path("push/subscribe/", push_views.subscribe, name="push_subscribe"),
    path("push/unsubscribe/", push_views.unsubscribe_device, name="push_unsubscribe"),
    path("push/preferences/", push_views.preferences, name="push_preferences"),
    path("notifications/read/", views.mark_notifications_read, name="mark_notifications_read"),
    path("notifications/viewed/", views.mark_notifications_viewed, name="mark_notifications_viewed"),
    path("health/", views.health, name="health"),
]
