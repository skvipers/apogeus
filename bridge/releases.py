"""Serve signed app releases and dynamic Windows AppInstaller manifest."""
from __future__ import annotations

import html
import ipaddress
import json
import re
from pathlib import Path
from urllib.parse import quote, urlsplit

from aiohttp import web

ALLOWED_EXTS = {".msix", ".apk", ".cer", ".json"}
SAFE_NAME = re.compile(r"^[A-Za-z0-9._+-]{1,128}$")
_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
DEFAULT_PUBLISHER = "CN=Apogeus Local Publisher"


def _valid_hostname(host: str) -> bool:
    if not host or len(host) > 253:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    return all(_HOST_LABEL_RE.fullmatch(label) for label in host.split("."))


def _format_host(host: str, port: int | None, scheme: str) -> str:
    host_part = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80
    if port is None or port == default_port:
        return host_part
    return f"{host_part}:{port}"


def normalize_origin(value: str) -> str:
    """Validate and normalize an explicit trusted http(s) origin."""
    if not isinstance(value, str):
        raise ValueError("Release origin must be a string")
    raw = value.strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise ValueError("Invalid release origin")
    parsed = urlsplit(raw)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Release origin must be http(s)://host[:port]")
    port = parsed.port
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("Invalid release origin port")
    if not _valid_hostname(parsed.hostname):
        raise ValueError("Invalid release origin host")
    return f"{parsed.scheme}://{_format_host(parsed.hostname, port, parsed.scheme)}"


def _parse_host_header(raw_host: str, scheme: str) -> tuple[str, int] | None:
    if not isinstance(raw_host, str):
        return None
    raw = raw_host.strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 or ch in "/?#@\\" for ch in raw):
        return None
    try:
        parsed = urlsplit(f"{scheme}://{raw}")
        port = parsed.port
    except ValueError:
        return None
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or not _valid_hostname(parsed.hostname)
    ):
        return None
    resolved_port = (443 if scheme == "https" else 80) if port is None else port
    if not (1 <= resolved_port <= 65535):
        return None
    return parsed.hostname, resolved_port


def _origin(
    req: web.Request,
    *,
    trusted_origin: str | None = None,
    manifest: dict | None = None,
) -> str | None:
    if trusted_origin:
        return trusted_origin
    if isinstance(manifest, dict) and manifest.get("origin"):
        try:
            return normalize_origin(manifest["origin"])
        except ValueError:
            pass
    scheme = "https" if req.secure else "http"
    transport = getattr(req, "transport", None)
    sockname = transport.get_extra_info("sockname") if transport is not None else None
    if not isinstance(sockname, tuple) or len(sockname) < 2:
        return None
    try:
        local_ip = ipaddress.ip_address(sockname[0])
        local_port = int(sockname[1])
    except (TypeError, ValueError):
        return None
    if isinstance(local_ip, ipaddress.IPv6Address) and local_ip.ipv4_mapped:
        local_ip = local_ip.ipv4_mapped
    sock_origin = f"{scheme}://{_format_host(str(local_ip), local_port, scheme)}"
    parsed_host = _parse_host_header(req.host, scheme)
    if parsed_host is not None:
        req_hostname, req_port = parsed_host
        if req_port == local_port:
            try:
                req_ip = ipaddress.ip_address(req_hostname)
            except ValueError:
                if local_ip.is_loopback and req_hostname.lower() == "localhost":
                    return f"{scheme}://{_format_host('localhost', req_port, scheme)}"
            else:
                if isinstance(req_ip, ipaddress.IPv6Address) and req_ip.ipv4_mapped:
                    req_ip = req_ip.ipv4_mapped
                if req_ip == local_ip or (local_ip.is_loopback and req_ip.is_loopback):
                    return f"{scheme}://{_format_host(str(req_ip), req_port, scheme)}"
    return sock_origin


def _read_manifest(releases_dir: Path) -> dict | None:
    path = releases_dir / "latest.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def render_appinstaller(origin: str, manifest: dict) -> str | None:
    win = (manifest.get("artifacts") or {}).get("windows")
    if not isinstance(win, dict):
        return None
    filename = win.get("filename")
    msix_ver = win.get("msix_version")
    if not filename or not msix_ver or not SAFE_NAME.fullmatch(str(filename)):
        return None
    publisher = str(manifest.get("publisher") or DEFAULT_PUBLISHER)
    package_name = str(win.get("package_name") or "Apogeus.Desktop")
    self_uri = f"{origin}/releases/Apogeus.appinstaller"
    pkg_uri = f"{origin}/releases/{quote(str(filename), safe='')}"
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<AppInstaller\n'
        '    xmlns="http://schemas.microsoft.com/appx/appinstaller/2018"\n'
        f'    Version="{html.escape(str(msix_ver), quote=True)}"\n'
        f'    Uri="{html.escape(self_uri, quote=True)}">\n'
        '  <MainPackage\n'
        f'      Name="{html.escape(package_name, quote=True)}"\n'
        f'      Publisher="{html.escape(publisher, quote=True)}"\n'
        f'      Version="{html.escape(str(msix_ver), quote=True)}"\n'
        '      ProcessorArchitecture="x64"\n'
        f'      Uri="{html.escape(pkg_uri, quote=True)}" />\n'
        '  <UpdateSettings>\n'
        '    <OnLaunch HoursBetweenUpdateChecks="0" />\n'
        '  </UpdateSettings>\n'
        '</AppInstaller>\n'
    )


def render_index(origin: str | None, releases_dir: Path, manifest: dict | None) -> str:
    ver = html.escape(str(manifest.get("version", "—"))) if manifest else "нет релизов"
    build = html.escape(str(manifest.get("build", ""))) if manifest else ""
    notes = html.escape(str(manifest.get("notes", ""))) if manifest else ""
    artifacts = (manifest or {}).get("artifacts") or {}
    win = artifacts.get("windows") if isinstance(artifacts, dict) else None
    and_art = artifacts.get("android") if isinstance(artifacts, dict) else None

    cards = []
    if isinstance(win, dict) and win.get("filename"):
        fn = quote(str(win["filename"]), safe="")
        size_mb = round((win.get("size") or 0) / (1024 * 1024), 1)
        cards.append(
            '<div class="card">'
            '<h2>Windows x64</h2>'
            f'<p><a class="btn primary" href="/releases/{fn}">Скачать и установить MSIX ({size_mb} МБ)</a></p>'
            f'<p><a href="/releases/Apogeus.appinstaller">Файл App Installer ({html.escape(str(win["filename"]))})</a></p>'
            '</div>'
        )
    if isinstance(and_art, dict) and and_art.get("filename"):
        fn = quote(str(and_art["filename"]), safe="")
        size_mb = round((and_art.get("size") or 0) / (1024 * 1024), 1)
        cards.append(
            '<div class="card">'
            '<h2>Android</h2>'
            f'<p><a class="btn primary" href="/releases/{fn}">Скачать APK ({size_mb} МБ)</a></p>'
            '</div>'
        )

    certs = []
    for cert_name, label in (
        ("Apogeus-publisher.cer", "Сертификат издателя Apogeus (для установки MSIX на Windows)"),
        ("locugard-local-ca.cer", "Корневой CA локальной сети (для доверия HTTPS на Windows и Android)"),
    ):
        if (releases_dir / cert_name).is_file():
            certs.append(f'<li><a href="/releases/{cert_name}">{html.escape(label)}</a></li>')

    certs_html = (
        '<div class="card"><h2>Сертификаты для нового устройства</h2><ul>'
        + "".join(certs)
        + '</ul></div>'
        if certs
        else ""
    )
    notes_html = f'<p class="notes">{notes}</p>' if notes else ""
    origin_html = f" · {html.escape(origin)}" if origin else ""
    title_ver = f"{ver}+{build}" if build else ver
    return f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Apogeus — Загрузка и обновления</title>
  <style>
    body {{ font-family: system-ui, -apple-system, Segoe UI, sans-serif; max-width: 720px; margin: 2rem auto; padding: 0 1rem; color: #1a242c; background: #f5f7f9; line-height: 1.5; }}
    h1 {{ margin-bottom: 0.25rem; }}
    .meta {{ color: #526370; margin-top: 0; }}
    .notes {{ background: #fff; border-left: 3px solid #365d74; padding: 0.75rem 1rem; border-radius: 6px; }}
    .card {{ background: #fff; border: 1px solid #d9e1e7; border-radius: 12px; padding: 1rem 1.25rem; margin: 1rem 0; }}
    .btn {{ display: inline-block; padding: 0.6rem 1.1rem; border-radius: 8px; text-decoration: none; font-weight: 600; }}
    .btn.primary {{ background: #365d74; color: #fff; }}
    a {{ color: #2b546b; }}
    ul {{ padding-left: 1.2rem; }}
  </style>
</head>
<body>
  <h1>Apogeus</h1>
  <p class="meta">Актуальная версия: <strong>{title_ver}</strong>{origin_html}</p>
  {notes_html}
  {"".join(cards) if cards else '<div class="card"><p>Релизы пока не опубликованы.</p></div>'}
  {certs_html}
</body>
</html>"""


def register_release_routes(
    api: web.Application,
    releases_dir: Path,
    *,
    origin: str | None = None,
) -> None:
    trusted_origin = normalize_origin(origin) if origin is not None else None

    async def index(req: web.Request) -> web.Response:
        manifest = _read_manifest(releases_dir)
        resolved_origin = _origin(req, trusted_origin=trusted_origin, manifest=manifest)
        return web.Response(
            text=render_index(resolved_origin, releases_dir, manifest),
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )

    async def latest(req: web.Request) -> web.Response:
        manifest = _read_manifest(releases_dir)
        if manifest is None:
            return web.json_response({"error": {"code": "not_found"}}, status=404)
        resolved_origin = _origin(req, trusted_origin=trusted_origin, manifest=manifest)
        payload = json.loads(json.dumps(manifest))
        artifacts = payload.get("artifacts")
        if isinstance(artifacts, dict):
            win = artifacts.get("windows")
            if isinstance(win, dict) and win.get("filename"):
                fname = str(win["filename"])
                if resolved_origin and SAFE_NAME.fullmatch(fname) and Path(fname).suffix.lower() in ALLOWED_EXTS:
                    win["url"] = f"{resolved_origin}/releases/{quote(fname, safe='')}"
                else:
                    win.pop("url", None)
                # Do not advertise appinstaller_url in latest.json: Windows disables
                # the ms-appinstaller: URI protocol by default, so older clients that
                # prefer appinstaller_url would fail instead of downloading the MSIX.
                win.pop("appinstaller_url", None)
            and_art = artifacts.get("android")
            if isinstance(and_art, dict) and and_art.get("filename"):
                fname = str(and_art["filename"])
                if resolved_origin and SAFE_NAME.fullmatch(fname) and Path(fname).suffix.lower() in ALLOWED_EXTS:
                    and_art["url"] = f"{resolved_origin}/releases/{quote(fname, safe='')}"
                else:
                    and_art.pop("url", None)
        return web.json_response(payload, headers={"Cache-Control": "no-store"})

    async def appinstaller(req: web.Request) -> web.Response:
        manifest = _read_manifest(releases_dir)
        resolved_origin = _origin(req, trusted_origin=trusted_origin, manifest=manifest)
        xml = render_appinstaller(resolved_origin, manifest) if (manifest and resolved_origin) else None
        if not xml:
            return web.Response(status=404, text="Not found")
        return web.Response(
            text=xml,
            content_type="application/appinstaller",
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )

    async def download(req: web.Request) -> web.StreamResponse:
        name = req.match_info["name"]
        if not SAFE_NAME.fullmatch(name):
            return web.Response(status=404, text="Not found")
        ext = Path(name).suffix.lower()
        if ext not in ALLOWED_EXTS:
            return web.Response(status=404, text="Not found")
        root = releases_dir.resolve()
        target = (root / name).resolve()
        if target.parent != root or not target.is_file():
            return web.Response(status=404, text="Not found")
        content_types = {
            ".msix": "application/msix",
            ".apk": "application/vnd.android.package-archive",
            ".cer": "application/pkix-cert",
            ".json": "application/json",
        }
        return web.FileResponse(
            target,
            headers={
                "Content-Type": content_types[ext],
                "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}",
            },
        )

    api.router.add_get("/releases", index)
    api.router.add_get("/releases/", index)
    api.router.add_get("/releases/latest.json", latest)
    api.router.add_get("/releases/Apogeus.appinstaller", appinstaller)
    api.router.add_get("/releases/{name}", download)
