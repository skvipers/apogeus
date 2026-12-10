"""Run the Apogeus service and its owner API in the same process."""

import argparse
import asyncio
import ipaddress
import os
from pathlib import Path
import threading
import ssl
import json
from filelock import FileLock
from aiohttp import web

from .core import ChannelApp
from .direct_owner import DirectOwner
from .server import application
from .locugard import LocuGard


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", required=True)
    parser.add_argument("--provider")
    parser.add_argument("--port", default=8766, type=int)
    parser.add_argument("--locugard-origin")
    parser.add_argument("--locugard-ca")
    args = parser.parse_args()
    token = os.environ.get("APOGEUS_DEV_TOKEN", "")
    identity = None
    if args.locugard_origin:
        identity = LocuGard(args.locugard_origin, os.environ.get("LOCUGARD_SERVICE_TOKEN_APOGEUS"), args.locugard_ca)
        token = None
    elif len(token) < 32 or not token.isascii():
        parser.error("Set APOGEUS_DEV_TOKEN to a random local development credential")
    state = Path(args.home) / "data" / "state"
    state.mkdir(parents=True, exist_ok=True)
    with FileLock(state / "owner_api.lock", timeout=0):
        serve(args, token, identity)


def run_configured(home, provider):
    home = Path(home)
    config = json.loads((home / "config/owner-channel.json").read_text(encoding="utf-8-sig"))
    mode = config.get("mode", "locugard" if "identity_origin" in config else "direct")
    host = config.get("host", "127.0.0.1")
    if mode == "direct":
        identity = DirectOwner(home / "config/owner-devices")
        if host == "localhost":
            host = "127.0.0.1"
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        tls_required = not loopback
    elif mode == "locugard":
        identity = LocuGard(config["identity_origin"], Path(config["service_key"]).read_text().strip(), config["ca"])
        tls_required = True
    else:
        raise ValueError(f"Unknown owner channel mode: {mode}")

    tls = None
    if tls_required or config.get("certificate") or config.get("private_key"):
        if not (config.get("certificate") and config.get("private_key")):
            raise ValueError("Owner API requires certificate and private_key for TLS on this address")
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(config["certificate"], config["private_key"])
    state = home / "data/state"
    state.mkdir(parents=True, exist_ok=True)
    extra = {"release_origin": config["release_origin"]} if config.get("release_origin") else {}
    with FileLock(state / "owner_api.lock", timeout=0):
        serve(argparse.Namespace(home=home, provider=provider, port=config.get("port", 8766)), None,
              identity, host=host, tls=tls, **extra)


def serve(args, token, identity=None, *, host="127.0.0.1", tls=None, release_origin=None):
    core = ChannelApp(args.home, provider_kind=args.provider)
    api = application(core, token, locugard=identity, release_origin=release_origin)
    loop = asyncio.new_event_loop()
    runner = web.AppRunner(api)

    async def start():
        await runner.setup()
        await web.TCPSite(runner, host, args.port, ssl_context=tls).start()

    loop.run_until_complete(start())
    worker = threading.Thread(target=loop.run_forever, name="owner-api")
    worker.start()
    try:
        core.run()
    except KeyboardInterrupt:
        pass
    finally:
        loop.call_soon_threadsafe(loop.stop)
        worker.join()
        loop.run_until_complete(runner.cleanup())
        loop.close()


if __name__ == "__main__":
    main()
