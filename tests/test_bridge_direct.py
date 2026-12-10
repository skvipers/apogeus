"""Direct owner login, device isolation, socket revocation and configured listeners."""
import asyncio
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

try:
    from aiohttp import WSMsgType
    from aiohttp.test_utils import TestClient, TestServer
    from bridge.__main__ import run_configured
    from bridge.core import ChannelApp
    from bridge.direct_owner import DirectOwner
    from bridge.server import application
    HAS_BRIDGE = True
except ImportError:
    HAS_BRIDGE = False


@unittest.skipUnless(HAS_BRIDGE, "owner channel dependencies unavailable")
class DirectOwnerTest(unittest.IsolatedAsyncioTestCase):
    async def test_device_session_and_revocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            devices = home / "config/owner-devices"
            devices.mkdir(parents=True)
            ids = ["a" * 32, "b" * 32]
            tokens = [device + "." + "S" * 43 for device in ids]
            for device, token in zip(ids, tokens):
                (devices / (device + ".sha256")).write_text(
                    hashlib.sha256(token.encode()).hexdigest() + "\n", encoding="ascii")
            app = application(ChannelApp(home, provider_kind="echo"), locugard=DirectOwner(devices))
            async with TestClient(TestServer(app)) as client:
                def auth(token):
                    return {"Authorization": "Bearer " + token}

                for device, token in zip(ids, tokens):
                    response = await client.get("/api/v1/session", headers=auth(token))
                    self.assertEqual(response.status, 200)
                    session = await response.json()
                    self.assertEqual((session["account_id"], session["device_id"], session["role"]),
                                     ("local-owner", device, "owner"))
                for wrong in ("../escape.abc", tokens[0] + "x", ids[0] + "."):
                    response = await client.get("/api/v1/session", headers=auth(wrong))
                    self.assertEqual(response.status, 401)

                ws = await client.ws_connect("/api/v1/events?after=0", headers=auth(tokens[0]))
                (devices / (ids[0] + ".sha256")).unlink()
                async with asyncio.timeout(6):
                    while (await ws.receive()).type != WSMsgType.CLOSE:
                        self.assertFalse(ws.closed)
                self.assertEqual(ws.close_code, 1008)
                self.assertEqual((await client.get("/api/v1/session", headers=auth(tokens[0]))).status, 401)
                self.assertEqual((await client.get("/api/v1/session", headers=auth(tokens[1]))).status, 200)

    def test_listener_requires_tls_off_loopback(self):
        with tempfile.TemporaryDirectory() as tmp, patch("bridge.__main__.serve") as serve:
            home = Path(tmp)
            config = home / "config/owner-channel.json"
            config.parent.mkdir()

            def run(**fields):
                config.write_text(json.dumps({"mode": "direct", **fields}), encoding="utf-8")
                run_configured(home, "echo")

            run()
            args, kwargs = serve.call_args
            self.assertEqual((kwargs["host"], args[0].port, kwargs["tls"]), ("127.0.0.1", 8766, None))
            self.assertIsInstance(args[2], DirectOwner)
            for host in ("0.0.0.0", "::", "example.test"):
                with self.assertRaisesRegex(ValueError, "TLS"):
                    run(host=host)
            with self.assertRaisesRegex(ValueError, "private_key"):
                run(certificate="cert")
            with patch("bridge.__main__.ssl.SSLContext") as tls:
                run(host="0.0.0.0", port=9876, certificate="cert.pem", private_key="key.pem")
            tls.return_value.load_cert_chain.assert_called_once_with("cert.pem", "key.pem")
            self.assertEqual(serve.call_args.kwargs["tls"], tls.return_value)
            self.assertEqual(serve.call_args.args[0].port, 9876)
