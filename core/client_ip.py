"""The visitor's real IP address behind Cloudflare.

Every request reaches Django the same way: browser -> Cloudflare -> cloudflared ->
nginx (127.0.0.1:8080) -> gunicorn. So REMOTE_ADDR is always 127.0.0.1, and the real
address is in the CF-Connecting-IP header, which Cloudflare sets and overwrites.

The header is trusted only when the request came through the local proxy. If the app
port were ever reachable directly, a visitor could send any CF-Connecting-IP; such a
request has a non-local REMOTE_ADDR, and then REMOTE_ADDR is used instead.
"""

import ipaddress

from django.http import HttpRequest

TRUSTED_PROXIES = frozenset({"127.0.0.1", "::1"})


def client_ip(request: HttpRequest) -> str:
    """CF-Connecting-IP from the local proxy if it is a valid address, otherwise REMOTE_ADDR."""
    remote_addr = request.META.get("REMOTE_ADDR", "")
    if remote_addr in TRUSTED_PROXIES:
        forwarded = request.META.get("HTTP_CF_CONNECTING_IP", "").strip()
        try:
            return str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
    return remote_addr
