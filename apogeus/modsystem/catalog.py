"""Owner-selected catalogs and immutable, digest-addressed module packages."""
import hashlib
import io
import json
import re
import tempfile
import tomllib
from pathlib import Path, PureWindowsPath
from urllib.parse import quote, urljoin, urlsplit
from zipfile import ZipFile, BadZipFile

from ..gateway import Gateway
from .manifest import ID_RE, Manifest, ManifestError
from .modcheck import check_module_boundaries

OFFICIAL = "https://github.com/skvipers/apogeus-modules"
LIMIT = 8 * 1024 * 1024
DIGEST = re.compile(r"[0-9a-f]{64}")
VERSION = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9.+_-]{0,63}")
REPO = re.compile(r"https://github\.com/([a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+)")
ASSET = re.compile(r"apogeus-module-([a-z][a-z0-9_]{1,31})-(.+)\.zip")


def https_url(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 1024 or any(
        c.isspace() or ord(c) < 32 or c in "\\{}" for c in value
    ):
        raise ValueError("invalid_catalog_url")
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment or url.netloc.endswith(":")):
        raise ValueError("invalid_catalog_url")
    if url.port == 0:
        raise ValueError("invalid_catalog_url")
    return value


def sources(home):
    path = home / "config/module-sources.json"
    if not path.exists():
        return [OFFICIAL]
    return checked_sources(json.loads(path.read_text(encoding="utf-8")))


def checked_sources(values):
    if not isinstance(values, list) or len(values) > 12:
        raise ValueError("invalid_catalog_sources")
    checked = []
    for value in values:
        value = https_url(value)
        if REPO.fullmatch(value.rstrip("/")):
            value = value.rstrip("/")
        if value not in checked:
            checked.append(value)
    return checked


def write_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(json.dumps(data).encode())
        except BaseException:
            out.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


class CatalogGateway(Gateway):
    def _validate_url(self, caller, url, *, require_https=False):
        return super()._validate_url(caller, url, require_https=True)


def fetch(url, hosts, limit, headers=None):
    gateway = CatalogGateway({}, {"catalog": hosts}, None)
    status, data = gateway.request("catalog", "GET", url, headers=headers,
                                   timeout=12, read_limit=limit+1)
    if status != 200 or len(data) > limit:
        raise ValueError("catalog_fetch_failed")
    return data


def entries(source):
    repo = REPO.fullmatch(source)
    if repo:
        releases = json.loads(fetch(f"https://api.github.com/repos/{repo[1]}/releases?per_page=10",
                                    ["api.github.com"], 1024*1024))
        rows = []
        for release in releases:
            if release.get("draft"):
                continue
            for asset in release.get("assets", []):
                name = ASSET.fullmatch(asset["name"])
                digest = str(asset.get("digest", "")).removeprefix("sha256:")
                if name and DIGEST.fullmatch(digest) and VERSION.fullmatch(name[2]):
                    url = f"{source}/releases/download/{quote(release['tag_name'], safe='')}/{quote(asset['name'])}"
                    rows.append(dict(id=name[1], version=name[2], sha256=digest, url=url))
    else:
        body = json.loads(fetch(source, [urlsplit(source).hostname], 256*1024))
        if not isinstance(body, dict) or body.get("schema") != 1 or not isinstance(body.get("modules"), list):
            raise ValueError("invalid_catalog")
        rows = body["modules"]
    found = {}
    for row in rows:
        mid, version, digest = (row[k] for k in ("id", "version", "sha256"))
        if not ID_RE.fullmatch(mid) or not VERSION.fullmatch(version) or not DIGEST.fullmatch(digest):
            raise ValueError("invalid_catalog")
        url = https_url(urljoin(source, row["url"]))
        archive_origin, catalog_origin = urlsplit(url), urlsplit(source)
        if (archive_origin.hostname, archive_origin.port or 443) != (catalog_origin.hostname, catalog_origin.port or 443):
            raise ValueError("invalid_catalog_asset_origin")
        found.setdefault(mid, dict(id=mid, version=version, sha256=digest, source=source, url=url))
    return list(found.values())


def package(root, row):
    mid, digest = row["id"], row["sha256"]
    parent = root / ".catalog" / mid
    target = parent / digest / mid
    if not target.is_dir():
        hosts = [urlsplit(row["url"]).hostname]
        if REPO.fullmatch(row["source"]):
            hosts += ["release-assets.githubusercontent.com", "objects.githubusercontent.com"]
        data = fetch(row["url"], hosts, LIMIT)
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("module_digest_mismatch")
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent) as tmp:
            stage = Path(tmp) / "package"
            try:
                with ZipFile(io.BytesIO(data)) as archive:
                    items = archive.infolist()
                    if len(items) > 256 or sum(i.file_size for i in items) > LIMIT:
                        raise ValueError("module_archive_too_large")
                    seen = set()
                    for item in items:
                        parts = item.filename.rstrip("/").split("/")
                        if (parts[0] != mid or len(parts) < 2 and not item.is_dir() or
                            any(not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,99}", p)
                                or p.endswith(".") or PureWindowsPath(p).is_reserved() for p in parts)
                            or (item.external_attr >> 28) == 10):
                            raise ValueError("invalid_module_archive")
                        key = tuple(p.casefold() for p in parts)
                        if key in seen:
                            raise ValueError("duplicate_module_file")
                        seen.add(key)
                        if not item.is_dir():
                            path = stage.joinpath(*parts)
                            path.parent.mkdir(parents=True, exist_ok=True)
                            path.write_bytes(archive.read(item))
            except BadZipFile:
                raise ValueError("invalid_module_archive") from None
            manifest_path = stage / mid / "module.toml"
            raw = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
            if raw.get("tier", "installed") != "installed" or raw.get("permissions", {}).get("core"):
                raise ManifestError("invalid_module_tier")
            m = Manifest.load(manifest_path, origin="plugins")
            if m.status == "deprecated" or not (stage / mid / "module.py").is_file() or check_module_boundaries(stage/mid, m.tier):
                raise ManifestError("invalid_module_package")
            stage.rename(target.parent)
    return Manifest.load(target / "module.toml", origin="plugins")


def active_packages(root, errors):
    for pointer in sorted((root / ".catalog").glob("*/active.json")):
        mid = pointer.parent.name
        if not ID_RE.fullmatch(mid):
            continue
        try:
            row = json.loads(pointer.read_text(encoding="utf-8"))
            if not DIGEST.fullmatch(row["sha256"]):
                raise ValueError("invalid_catalog_receipt")
        except (OSError, ValueError, KeyError, TypeError):
            errors.append(f"{mid}: invalid_catalog_receipt")
            continue
        yield pointer.parent / row["sha256"] / mid / "module.toml", None
