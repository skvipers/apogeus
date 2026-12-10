"""Verify owner sessions against the local LocuGard HTTPS service."""

import asyncio
import ssl
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout

from .store import require


class LocuGard:
    def __init__(self, origin, service_token, ca):
        url = urlsplit(origin)
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment or url.path not in ("", "/"):
            raise ValueError("LocuGard requires an HTTPS origin")
        if not service_token:
            raise ValueError("LocuGard service credential required")
        self.endpoint = origin.rstrip("/") + "/api/service/introspect"
        self.headers = {"Authorization": "Bearer " + service_token}
        self.tls = ssl.create_default_context(cafile=ca)

    async def verify(self, req, *, touch=True):
        scheme, _, token = req.headers.get("Authorization", "").partition(" ")
        require(scheme.lower() == "bearer" and bool(token.strip()), 401, "unauthorized")
        body = dict(token=token, audience="apogeus", peer_ip=req.remote, touch_activity=touch)
        try:
            async with ClientSession(timeout=ClientTimeout(total=4)) as client:
                async with client.post(self.endpoint, json=body, headers=self.headers,
                                       ssl=self.tls, allow_redirects=False) as response:
                    require(response.status == 200, 503, "identity_service_unavailable")
                    claims = await response.json()
        except (ClientError, asyncio.TimeoutError, ValueError):
            require(False, 503, "identity_service_unavailable")
        require(isinstance(claims, dict) and claims.get("active") is True, 401, "unauthorized")
        guest_route = (req.method, req.path) in {
            ("GET", "/api/v1/session"), ("GET", "/api/v1/guest/messages"), ("POST", "/api/v1/guest/messages"),
        }
        require(claims.get("audience") == "apogeus" and
                (claims.get("role") == "owner" or (guest_route and claims.get("role") == "guest"))
                and all(isinstance(claims.get(k), str) and claims[k] for k in ("account_id", "device_id", "session_id")),
                403, "owner_required")
        return claims
