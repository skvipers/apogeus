"""Tests for /releases/ static distribution and dynamic AppInstaller generation."""
import json
import tempfile
import unittest
from pathlib import Path

try:
    from aiohttp.test_utils import AioHTTPTestCase
    from bridge.server import application
    from bridge.store import Store
    _HAS_AIOHTTP = True
except ImportError:
    AioHTTPTestCase = unittest.TestCase
    _HAS_AIOHTTP = False


class _DummyCore:
    def __init__(self, tmp: Path):
        self.store = Store(tmp / "owner_api.sqlite3")
        self.releases = tmp / "releases"
        self.releases.mkdir(parents=True, exist_ok=True)


@unittest.skipUnless(_HAS_AIOHTTP, "aiohttp not installed")
class ReleasesTest(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.core = _DummyCore(root)
        self.releases = self.core.releases
        (self.releases / "Apogeus-0.1.0.8-x64.msix").write_bytes(b"MSIX-DATA")
        (self.releases / "Apogeus-0.1.0+8.apk").write_bytes(b"APK-DATA")
        (self.releases / "Apogeus-publisher.cer").write_bytes(b"CER-DATA")
        (self.releases / "secret.key").write_bytes(b"SECRET")
        (self.releases / "latest.json").write_text(
            json.dumps(
                {
                    "version": "0.1.0",
                    "build": 8,
                    "api_version": 1,
                    "notes": "Auto-update test",
                    "publisher": "CN=Apogeus Local Publisher",
                    "artifacts": {
                        "windows": {
                            "filename": "Apogeus-0.1.0.8-x64.msix",
                            "msix_version": "0.1.0.8",
                            "size": 9,
                            "sha256": "abc",
                        },
                        "android": {
                            "filename": "Apogeus-0.1.0+8.apk",
                            "size": 8,
                            "sha256": "def",
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        return application(
            self.core,
            token="t" * 32,
            releases_dir=self.releases,
        )

    async def tearDownAsync(self):
        await super().tearDownAsync()
        self._tmp.cleanup()

    async def test_public_release_endpoints_and_security(self):
        r = await self.client.get("/releases/latest.json")
        self.assertEqual(r.status, 200)
        data = await r.json()
        self.assertEqual(data["build"], 8)
        self.assertTrue(data["artifacts"]["windows"]["url"].endswith("/releases/Apogeus-0.1.0.8-x64.msix"))
        self.assertNotIn("appinstaller_url", data["artifacts"]["windows"])

        r = await self.client.get("/releases/Apogeus.appinstaller")
        self.assertEqual(r.status, 200)
        xml = await r.text()
        self.assertIn('Version="0.1.0.8"', xml)
        self.assertIn("/releases/Apogeus-0.1.0.8-x64.msix", xml)

        r = await self.client.get("/releases/")
        self.assertEqual(r.status, 200)
        html_body = await r.text()
        self.assertIn("0.1.0+8", html_body)
        self.assertIn("Apogeus.appinstaller", html_body)
        self.assertIn("Apogeus-publisher.cer", html_body)

        r = await self.client.get("/releases/Apogeus-0.1.0.8-x64.msix")
        self.assertEqual(r.status, 200)
        self.assertEqual(await r.read(), b"MSIX-DATA")

        # Disallowed extension and traversal must be rejected
        self.assertEqual((await self.client.get("/releases/secret.key")).status, 404)
        self.assertEqual((await self.client.get("/releases/..%2Fowner_api.sqlite3")).status, 404)

        # API routes still require authentication
        self.assertEqual((await self.client.get("/api/v1/session")).status, 401)

    async def test_untrusted_host_header_cannot_poison_release_origins(self):
        expected_origin = f"http://127.0.0.1:{self.server.port}"
        for bad_host in (
            "evil.example",
            "evil.example:9999",
            f"127.0.0.1:{self.server.port + 1}",
            "user@evil.example",
            "evil.example/attack",
        ):
            r = await self.client.get("/releases/latest.json", headers={"Host": bad_host})
            self.assertEqual(r.status, 200)
            data = await r.json()
            self.assertEqual(
                data["artifacts"]["windows"]["url"],
                f"{expected_origin}/releases/Apogeus-0.1.0.8-x64.msix",
            )
            self.assertEqual(
                data["artifacts"]["android"]["url"],
                f"{expected_origin}/releases/Apogeus-0.1.0%2B8.apk",
            )

            r = await self.client.get("/releases/Apogeus.appinstaller", headers={"Host": bad_host})
            self.assertEqual(r.status, 200)
            xml = await r.text()
            self.assertIn(f'Uri="{expected_origin}/releases/Apogeus.appinstaller"', xml)
            self.assertIn(f'Uri="{expected_origin}/releases/Apogeus-0.1.0.8-x64.msix"', xml)
            self.assertNotIn("evil.example", xml)

            r = await self.client.get("/releases/", headers={"Host": bad_host})
            self.assertEqual(r.status, 200)
            html_body = await r.text()
            self.assertIn(expected_origin, html_body)
            self.assertNotIn("evil.example", html_body)

        # Matching loopback alias on the same listening port is allowed
        r = await self.client.get(
            "/releases/latest.json", headers={"Host": f"localhost:{self.server.port}"}
        )
        self.assertEqual(r.status, 200)
        data = await r.json()
        self.assertEqual(
            data["artifacts"]["windows"]["url"],
            f"http://localhost:{self.server.port}/releases/Apogeus-0.1.0.8-x64.msix",
        )

    async def test_configured_release_origin_overrides_host_header(self):
        from aiohttp.test_utils import TestClient, TestServer

        with self.assertRaises(ValueError):
            application(
                self.core,
                token="t" * 32,
                releases_dir=self.releases,
                release_origin="https://updates.example/subpath",
            )

        app = application(
            self.core,
            token="t" * 32,
            releases_dir=self.releases,
            release_origin="https://updates.example:8443/",
        )
        async with TestClient(TestServer(app)) as client:
            r = await client.get("/releases/latest.json", headers={"Host": "evil.example"})
            self.assertEqual(r.status, 200)
            data = await r.json()
            self.assertEqual(
                data["artifacts"]["windows"]["url"],
                "https://updates.example:8443/releases/Apogeus-0.1.0.8-x64.msix",
            )
            r = await client.get("/releases/Apogeus.appinstaller", headers={"Host": "evil.example"})
            self.assertEqual(r.status, 200)
            xml = await r.text()
            self.assertIn('Uri="https://updates.example:8443/releases/Apogeus.appinstaller"', xml)
            self.assertNotIn("evil.example", xml)
