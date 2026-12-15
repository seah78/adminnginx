import ipaddress
import os

from django.contrib.auth import get_user_model
from django.shortcuts import redirect
from django.urls import reverse
from django_otp.plugins.otp_totp.models import TOTPDevice

# non indexation des pages
class NoIndexMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response["X-Robots-Tag"] = "noindex, nofollow, noarchive, nosnippet"
        return response


def is_trusted_home_request(request):
    try:
        peer = ipaddress.ip_address(request.META.get("REMOTE_ADDR", ""))
        proxy = ipaddress.ip_address(os.environ.get("ADMINNGINX_TRUSTED_PROXY_IP", ""))
        if peer != proxy:
            return False
        client = ipaddress.ip_address(request.META.get("HTTP_X_ADMINNGINX_CLIENT_IP", ""))
        networks = [ipaddress.ip_network(entry.strip(), strict=True)
                    for entry in os.environ.get("ADMINNGINX_HOME_NETWORKS", "").split(",")
                    if entry.strip()]
        return any(network.prefixlen > 0 and client in network for network in networks)
    except ValueError:
        return False


class TrustedHomeMiddleware:
    """Grant a request-local identity only through the explicitly trusted proxy."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path.startswith(("/accounts/", "/adminsecret/", "/security/")):
            return self.get_response(request)

        username = os.environ.get("ADMINNGINX_HOME_USER", "")
        if username and is_trusted_home_request(request):
            users = get_user_model()
            user = users.objects.filter(
                **{users.USERNAME_FIELD: username}, is_active=True, is_superuser=True,
            ).first()
            if user and TOTPDevice.objects.filter(user=user, confirmed=True).exists():
                request.user = user
                request.adminnginx_trusted_home = True
        return self.get_response(request)


# 2FA
class RequireTwoFactorMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if getattr(request, "adminnginx_trusted_home", False):
            return self.get_response(request)
        if not request.user.is_authenticated:
            return self.get_response(request)

        allowed_paths = [
            reverse("two_factor_verify"),
            reverse("logout"),
        ]

        if request.path in allowed_paths:
            return self.get_response(request)

        has_2fa = TOTPDevice.objects.filter(
            user=request.user,
            confirmed=True,
        ).exists()
        
        if not has_2fa:
            request.session["two_factor_verified"] = True
            return self.get_response(request)

        if has_2fa and not request.session.get("two_factor_verified"):
            return redirect("two_factor_verify")

        return self.get_response(request)
