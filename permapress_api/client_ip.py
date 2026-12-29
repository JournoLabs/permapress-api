"""Whose address a request came from.

The web app's `/api/` calls arrive from Vercel, so Traefik sees Vercel's address. The
app's proxy function (permapress `apps/web/api/_lib/proxy.ts`) sends the visitor's in
``X-Permapress-Client-IP``, with ``WEB_PROXY_SECRET`` to show that it wrote it.
"""

from __future__ import annotations

import hmac
import ipaddress
from typing import TYPE_CHECKING

from django.conf import settings

if TYPE_CHECKING:
    from django.http import HttpRequest
    from rest_framework.request import Request

IPV6 = 6


def _from_web_proxy(request: HttpRequest | Request) -> str | None:
    secret = settings.WEB_PROXY_SECRET
    sent = request.headers.get("x-permapress-proxy-secret", "")
    if not secret or not hmac.compare_digest(sent.encode(), secret.encode()):
        return None
    try:
        given = request.headers.get("x-permapress-client-ip", "")
        return str(ipaddress.ip_address(given.strip()))
    except ValueError:
        return None


def client_ip(request: HttpRequest | Request) -> str:
    """The visitor's address: the web proxy's word for it, else the one Traefik saw."""
    visitor = _from_web_proxy(request)
    if visitor:
        return visitor
    # Traefik writes the last entry. Any before it are the client's own claim.
    forwarded = request.headers.get("x-forwarded-for", "").rsplit(",", 1)[-1].strip()
    return forwarded or request.META.get("REMOTE_ADDR", "")


def address_key(ip: str) -> str:
    """What a limit counts ``ip`` by. One visitor holds a whole IPv6 /64."""
    try:
        parsed = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if parsed.version != IPV6:
        return str(parsed)
    if parsed.ipv4_mapped:
        return str(parsed.ipv4_mapped)
    return str(ipaddress.ip_network((parsed, 64), strict=False).network_address)
