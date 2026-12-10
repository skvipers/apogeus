"""Authenticate one provisioned owner device by its bearer credential."""
import asyncio
import hashlib
import hmac
from pathlib import Path
import re

from .store import require


class DirectOwner:
    def __init__(self, devices: Path):
        self.devices = devices

    async def verify(self, req, *, touch=True):
        scheme, _, token = req.headers.get("Authorization", "").partition(" ")
        match = re.fullmatch(r"([0-9a-f]{32})\.[A-Za-z0-9_-]+", token)
        require(scheme.lower() == "bearer" and match is not None, 401, "unauthorized")
        device_id = match[1]
        try:
            stored = await asyncio.to_thread((self.devices / f"{device_id}.sha256").read_bytes)
        except FileNotFoundError:
            stored = b""
        except OSError:
            require(False, 503, "identity_service_unavailable")
        digest = hashlib.sha256(token.encode("ascii")).hexdigest().encode("ascii")
        require(hmac.compare_digest(stored.strip().lower(), digest), 401, "unauthorized")
        return {"role": "owner", "account_id": "local-owner", "device_id": device_id}
