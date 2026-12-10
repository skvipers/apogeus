"""Менеджер установки и авторизации ACP-провайдеров в <home>/data/providers/<kind>/ (как в T3 Code).

Скачивает официальные бинарные релизы (ZIP/tar.gz с проверкой SHA-256) и изолированные npm-пакеты
из публичного ACP Registry (https://cdn.agentclientprotocol.com/registry/v1/latest/registry.json)
строго в папку экземпляра — без правки системного PATH и без сторонних Python-зависимостей.
"""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath

from .acp_client import acp_authenticate, probe_acp_models
from ..runtime.childenv import child_env
from ..runtime.proc import NO_WINDOW

REGISTRY_URL = "https://cdn.agentclientprotocol.com/registry/v1/latest/registry.json"
USER_AGENT = "apogeus/1.0"
_SAFE_KIND_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}\Z")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_NPM_PKG_RE = re.compile(
    r"^(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*(?:@[0-9A-Za-z][0-9A-Za-z._+-]*)?\Z"
)
MAX_DOWNLOAD_BYTES = 256 * 1024 * 1024
MAX_EXTRACTED_BYTES = 512 * 1024 * 1024
MAX_ARCHIVE_FILES = 5000
_COPY_CHUNK = 65536

# Mapping from Apogeus kind -> official ACP Registry ID
INSTALLABLE_PROVIDERS: dict[str, dict] = {
    "antigravity": {
        "registry_id": "antigravity-acp",
        "label": "Antigravity (Gemini)",
        "keep_env_prefixes": (),
    },
    "kimi": {
        "registry_id": "kimi-code",
        "label": "Kimi Code",
        "keep_env_prefixes": ("kimi", "moonshot"),
    },
    "gemini": {
        "registry_id": "gemini",
        "label": "Gemini CLI",
        "keep_env_prefixes": ("gemini", "google"),
    },
    "opencode": {
        "registry_id": "opencode",
        "label": "OpenCode",
        "keep_env_prefixes": ("opencode", "anthropic", "openai", "google"),
    },
}


class InstallError(Exception):
    """Ошибка скачивания или установки провайдера из ACP Registry."""


def platform_key() -> str:
    sys_name = platform.system().lower()
    mach = platform.machine().lower()
    arch = "aarch64" if mach in ("arm64", "aarch64") else "x86_64"
    if sys_name.startswith("win"):
        return f"windows-{arch}"
    if sys_name == "darwin":
        return f"darwin-{arch}"
    return f"linux-{arch}"


def catalog_options(kind: str, options: list) -> list:
    """Keep the saved Antigravity option stable across ACP configId changes."""
    if kind != "antigravity":
        return options
    has_public_id = any(isinstance(o, dict) and o.get("id") == "thought_level" for o in options)
    result = []
    for opt in options:
        if isinstance(opt, dict) and opt.get("id") == "thinking_level":
            if not has_public_id:
                result.append({**opt, "id": "thought_level"})
        else:
            result.append(opt)
    return result


def catalog_models(kind: str, models: list) -> list:
    return [{**m, "options": catalog_options(kind, m["options"])}
            if isinstance(m, dict) and isinstance(m.get("options"), list) else m for m in models]


def _is_reparse_point(st: os.stat_result) -> bool:
    return bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _is_ordinary_dir(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode) and not _is_reparse_point(st)


def _is_ordinary_file(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode) and not _is_reparse_point(st)


def _validate_kind(kind: str) -> str:
    k = str(kind or "")
    if not _SAFE_KIND_RE.fullmatch(k):
        raise InstallError(f"некорректный идентификатор провайдера: {kind!r}")
    return k


def provider_dir(data_dir: Path, kind: str) -> Path:
    k = _validate_kind(kind)
    root = (Path(data_dir) / "providers").resolve()
    target = (root / k).resolve()
    if target.parent != root or target == root:
        raise InstallError(f"небезопасный путь каталога провайдера: {kind!r}")
    return target


def managed_info(data_dir: Path | None, kind: str) -> dict | None:
    """Прочитать install.json управляемого провайдера и убедиться, что исполняемый файл на месте."""
    if data_dir is None or not kind:
        return None
    try:
        pdir = provider_dir(data_dir, kind)
    except InstallError:
        return None
    if not _is_ordinary_dir(pdir):
        return None
    meta_path = pdir / "install.json"
    if not _is_ordinary_file(meta_path):
        return None
    try:
        info = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict):
        return None
    cmd = info.get("command")
    if not isinstance(cmd, list) or not cmd:
        return None
    try:
        pdir_resolved = pdir.resolve()
        exe = Path(str(cmd[0]))
        exe_resolved = exe.resolve()
    except OSError:
        return None
    if not exe_resolved.is_relative_to(pdir_resolved) or not exe_resolved.is_file():
        return None
    return info


def resolve_managed_command(data_dir: Path | None, kind: str) -> list[str] | None:
    info = managed_info(data_dir, kind)
    if info is None:
        return None
    return [str(x) for x in info["command"]]


def _validate_https_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise InstallError(f"разрешены только HTTPS-ссылки: {url}")
    return url


def _http_get_bytes(url: str, *, gateway=None, timeout_s: int = 120, max_bytes: int = MAX_DOWNLOAD_BYTES) -> bytes:
    _validate_https_url(url)
    if gateway is not None:
        try:
            status, body = gateway.request(
                "provider.installer",
                "GET",
                url,
                headers={"User-Agent": USER_AGENT},
                timeout=timeout_s,
            )
            if status == 200:
                if len(body) > max_bytes:
                    raise InstallError(f"размер загрузки превышает лимит ({max_bytes} байт): {url}")
                return body
            raise InstallError(f"HTTP {status} при загрузке {url}")
        except Exception as exc:
            if isinstance(exc, InstallError):
                raise
            # Redirect to CDN/release-assets or unlisted host in legacy config: verify host and fail clearly
            raise InstallError(f"не удалось скачать {url}: {exc}") from None
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            if resp.status != 200:
                raise InstallError(f"HTTP {resp.status} при загрузке {url}")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(_COPY_CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise InstallError(f"размер загрузки превышает лимит ({max_bytes} байт): {url}")
                chunks.append(chunk)
            return b"".join(chunks)
    except (OSError, urllib.error.URLError) as exc:
        raise InstallError(f"не удалось скачать {url}: {exc}") from None


def fetch_registry(*, gateway=None) -> dict:
    raw = _http_get_bytes(REGISTRY_URL, gateway=gateway, timeout_s=20)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise InstallError(f"битый JSON в ACP Registry: {exc}") from None
    if not isinstance(data, dict) or not isinstance(data.get("agents"), list):
        raise InstallError("неожиданный формат ACP Registry")
    return data


def _safe_archive_member_path(dest_resolved: Path, raw_name: str, *, label: str) -> Path:
    if not raw_name or "\x00" in raw_name:
        raise InstallError(f"небезопасный путь в {label}: {raw_name!r}")
    if raw_name.startswith(("/", "\\")) or PureWindowsPath(raw_name).drive:
        raise InstallError(f"небезопасный путь в {label}: {raw_name}")
    norm = raw_name.replace("\\", "/")
    posix = PurePosixPath(norm)
    if posix.is_absolute():
        raise InstallError(f"небезопасный путь в {label}: {raw_name}")
    parts = [p for p in posix.parts if p not in ("", ".")]
    if not parts or any(p == ".." or ":" in p for p in parts):
        raise InstallError(f"небезопасный путь в {label}: {raw_name}")
    target = (dest_resolved / PurePosixPath(*parts)).resolve()
    if target == dest_resolved or not target.is_relative_to(dest_resolved):
        raise InstallError(f"небезопасный путь в {label}: {raw_name}")
    cur = dest_resolved
    for part in parts[:-1]:
        cur = cur / part
        if cur.exists() and not _is_ordinary_dir(cur):
            raise InstallError(f"небезопасный каталог в {label}: {raw_name}")
    return target


def _copy_bounded(src, dst, remaining: int, *, label: str) -> int:
    written = 0
    while True:
        chunk = src.read(_COPY_CHUNK)
        if not chunk:
            return written
        written += len(chunk)
        if written > remaining:
            raise InstallError(f"превышен лимит распаковки {label} ({MAX_EXTRACTED_BYTES} байт)")
        dst.write(chunk)


def _safe_extract_zip(blob: bytes, dest: Path) -> None:
    dest_resolved = dest.resolve()
    file_count = 0
    total_bytes = 0
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            for member in zf.infolist():
                name = member.filename
                mode = member.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise InstallError(f"символическая ссылка в архиве запрещена: {name}")
                if not name or name.endswith("/") or member.is_dir():
                    if name and name not in ("/", "./", "."):
                        _safe_archive_member_path(dest_resolved, name.rstrip("/"), label="архиве")
                    continue
                file_count += 1
                if file_count > MAX_ARCHIVE_FILES:
                    raise InstallError(f"слишком много файлов в архиве (лимит {MAX_ARCHIVE_FILES})")
                target = _safe_archive_member_path(dest_resolved, name, label="архиве")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member, "r") as src, target.open("wb") as dst:
                    total_bytes += _copy_bounded(src, dst, MAX_EXTRACTED_BYTES - total_bytes, label="архива")
    except zipfile.BadZipFile as exc:
        raise InstallError(f"повреждённый zip-архив: {exc}") from None


def _safe_extract_tar(blob: bytes, dest: Path) -> None:
    dest_resolved = dest.resolve()
    file_count = 0
    total_bytes = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:*") as tf:
            for member in tf.getmembers():
                if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                    raise InstallError(f"небезопасный элемент в tar-архиве: {member.name}")
                if member.isdir():
                    if member.name and member.name not in (".", "./"):
                        _safe_archive_member_path(dest_resolved, member.name.rstrip("/"), label="tar-архиве")
                    continue
                if not member.isfile():
                    continue
                file_count += 1
                if file_count > MAX_ARCHIVE_FILES:
                    raise InstallError(f"слишком много файлов в tar-архиве (лимит {MAX_ARCHIVE_FILES})")
                target = _safe_archive_member_path(dest_resolved, member.name, label="tar-архиве")
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is not None:
                    with extracted, target.open("wb") as dst:
                        total_bytes += _copy_bounded(extracted, dst, MAX_EXTRACTED_BYTES - total_bytes, label="tar-архива")
    except tarfile.TarError as exc:
        raise InstallError(f"повреждённый tar-архив: {exc}") from None


def _find_npm() -> str | None:
    for name in ("npm.cmd", "npm"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _resolve_npm_bin(prefix_dir: Path, pkg_spec: str) -> Path | None:
    prefix_resolved = prefix_dir.resolve()
    bin_dir = prefix_resolved / "node_modules" / ".bin"
    # Package name without scope or version: '@moonshot-ai/kimi-code@2.8.1' -> 'kimi-code'
    base = pkg_spec
    if base.startswith("@"):
        base = base.split("/", 1)[-1]
    base = base.split("@", 1)[0]
    short = base.split("-", 1)[0]
    exts = (".cmd", ".exe", "") if os.name == "nt" else ("",)
    candidates = []
    for stem in dict.fromkeys((base, short)):
        if not stem or "/" in stem or "\\" in stem or ".." in stem:
            continue
        for ext in exts:
            candidates.append(bin_dir / f"{stem}{ext}")
    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if resolved.is_relative_to(prefix_resolved) and resolved.is_file():
            return cand
    if _is_ordinary_dir(bin_dir):
        for ext in exts:
            found = []
            for p in sorted(bin_dir.iterdir()):
                try:
                    resolved = p.resolve()
                except OSError:
                    continue
                if resolved.is_relative_to(prefix_resolved) and resolved.is_file() and (not ext or p.suffix.lower() == ext):
                    found.append(p)
            if found:
                return found[0]
    return None


def _safe_extra_args(raw_args) -> list[str]:
    if raw_args is None:
        return []
    if not isinstance(raw_args, (list, tuple)):
        raise InstallError("поле args в ACP Registry должно быть списком")
    return [str(x) for x in raw_args if str(x).strip()]


def _safe_cmd_rel(cmd_rel: str) -> PurePosixPath:
    raw = str(cmd_rel or "").strip()
    if not raw or "\x00" in raw:
        raise InstallError("в ACP Registry указан пустой cmd")
    if raw.startswith(("/", "\\")) or PureWindowsPath(raw).drive:
        raise InstallError(f"небезопасный путь cmd в ACP Registry: {cmd_rel}")
    norm = raw.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    posix = PurePosixPath(norm)
    if posix.is_absolute():
        raise InstallError(f"небезопасный путь cmd в ACP Registry: {cmd_rel}")
    parts = [p for p in posix.parts if p not in ("", ".")]
    if not parts or any(p == ".." or ":" in p for p in parts):
        raise InstallError(f"небезопасный путь cmd в ACP Registry: {cmd_rel}")
    return PurePosixPath(*parts)


def _install_binary(stage: Path, bin_spec: dict, *, gateway=None) -> list[str]:
    url = str(bin_spec.get("archive") or "").strip()
    cmd_rel = str(bin_spec.get("cmd") or "").strip()
    extra_args = _safe_extra_args(bin_spec.get("args"))
    expected_sha = str(bin_spec.get("sha256") or "").strip().lower()
    if not url or not cmd_rel:
        raise InstallError("в ACP Registry нет archive/cmd для этой платформы")
    _validate_https_url(url)
    safe_cmd = _safe_cmd_rel(cmd_rel)
    if not _SHA256_RE.fullmatch(expected_sha):
        raise InstallError("в ACP Registry отсутствует корректная контрольная сумма SHA-256")
    blob = _http_get_bytes(url, gateway=gateway, timeout_s=180)
    actual = hashlib.sha256(blob).hexdigest().lower()
    if not hmac.compare_digest(actual, expected_sha):
        raise InstallError(f"не совпала контрольная сумма SHA-256 ({actual[:12]} != {expected_sha[:12]})")
    stage_resolved = stage.resolve()
    url_path = urllib.parse.urlparse(url).path.lower()
    if url_path.endswith(".zip"):
        _safe_extract_zip(blob, stage_resolved)
    elif url_path.endswith((".tar.gz", ".tgz", ".tar.xz")):
        _safe_extract_tar(blob, stage_resolved)
    else:
        # Standalone binary
        out_name = safe_cmd.name
        if out_name in ("", ".", ".."):
            raise InstallError(f"некорректное имя бинарного файла: {cmd_rel}")
        out_file = (stage_resolved / out_name).resolve()
        if not out_file.is_relative_to(stage_resolved):
            raise InstallError(f"небезопасный путь cmd в ACP Registry: {cmd_rel}")
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_bytes(blob)
    exe = (stage_resolved / safe_cmd).resolve()
    if not exe.is_relative_to(stage_resolved) or not _is_ordinary_file(exe):
        # Archives sometimes contain a single nested release directory
        matches = [
            p for p in sorted(stage_resolved.rglob(safe_cmd.name))
            if _is_ordinary_file(p) and p.resolve().is_relative_to(stage_resolved)
        ]
        if not matches:
            raise InstallError(f"после распаковки не найден исполняемый файл {cmd_rel}")
        exe = matches[0].resolve()
    if os.name != "nt":
        try:
            exe.chmod(exe.stat().st_mode | 0o755)
        except OSError:
            pass
    return [str(exe), *extra_args]


def _install_npx(stage: Path, npx_spec: dict) -> list[str]:
    pkg = str(npx_spec.get("package") or "").strip()
    extra_args = _safe_extra_args(npx_spec.get("args"))
    if not pkg:
        raise InstallError("в ACP Registry не указан npm-пакет")
    if not _NPM_PKG_RE.fullmatch(pkg) or ".." in pkg:
        raise InstallError(f"некорректное имя npm-пакета в ACP Registry: {pkg}")
    npm = _find_npm()
    if not npm:
        raise InstallError("для установки требуется Node.js / npm (не найден npm в PATH)")
    stage.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(
            [npm, "install", "--no-audit", "--no-fund", "--prefix", str(stage), "--", pkg],
            capture_output=True,
            cwd=stage,
            timeout=240,
            env=child_env(python=False, bytecode=True),
            creationflags=NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        raise InstallError("превышен таймаут установки npm-пакета (240 с)") from None
    except OSError as exc:
        raise InstallError(f"ошибка запуска npm: {exc}") from None
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip() or proc.stdout.decode("utf-8", "replace").strip()
        raise InstallError(f"npm install завершился с кодом {proc.returncode}: {err[-400:]}")
    exe = _resolve_npm_bin(stage, pkg)
    if exe is None:
        raise InstallError(f"после установки {pkg} не найден бинарник в node_modules/.bin")
    return [str(exe), *extra_args]


def _save_install_meta(target: Path, info: dict) -> None:
    meta = target / "install.json"
    tmp = meta.with_suffix(".tmp")
    tmp.write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(meta)


def install_provider(
    data_dir: Path,
    kind: str,
    *,
    gateway=None,
    registry_data: dict | None = None,
) -> dict:
    """Установить провайдер из официального ACP Registry в <home>/data/providers/<kind>/."""
    meta = INSTALLABLE_PROVIDERS.get(kind)
    if meta is None:
        raise InstallError(
            f"автоустановка не поддерживается для «{kind}». Доступны: {', '.join(INSTALLABLE_PROVIDERS)}"
        )
    reg = registry_data if registry_data is not None else fetch_registry(gateway=gateway)
    reg_id = meta["registry_id"]
    agent = next((a for a in reg.get("agents", ()) if isinstance(a, dict) and a.get("id") == reg_id), None)
    if agent is None:
        raise InstallError(f"агент «{reg_id}» не найден в ACP Registry")

    version = str(agent.get("version") or "latest")
    dist = agent.get("distribution") or {}
    plat = platform_key()

    target = provider_dir(data_dir, kind)
    providers_root = target.parent
    providers_root.mkdir(parents=True, exist_ok=True)
    if not _is_ordinary_dir(providers_root):
        raise InstallError("каталог провайдеров не является обычной папкой")
    if target.exists() or target.is_symlink():
        if not _is_ordinary_dir(target):
            raise InstallError(f"каталог провайдера «{kind}» является ссылкой или необычным файлом")
    stage = Path(tempfile.mkdtemp(prefix=f".{kind}.stage-", dir=providers_root))

    try:
        bin_map = dist.get("binary") if isinstance(dist.get("binary"), dict) else {}
        if plat in bin_map and isinstance(bin_map[plat], dict):
            stage_cmd = _install_binary(stage, bin_map[plat], gateway=gateway)
            install_method = "binary"
        elif isinstance(dist.get("npx"), dict):
            stage_cmd = _install_npx(stage, dist["npx"])
            install_method = "npx"
        else:
            raise InstallError(f"нет дистрибутива для платформы {plat} ({reg_id})")

        # Move from temp directory to final install path and update executable path
        try:
            rel_exe = Path(stage_cmd[0]).resolve().relative_to(stage.resolve())
        except ValueError:
            raise InstallError("исполняемый файл провайдера выходит за пределы каталога установки") from None
        backup = providers_root / f".{kind}.old-{secrets.token_hex(6)}"
        if target.exists():
            target.rename(backup)
        try:
            stage.rename(target)
        except OSError:
            if backup.exists() and not target.exists():
                backup.rename(target)
            raise
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)

        final_cmd = [str((target / rel_exe).resolve()), *stage_cmd[1:]]
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise

    # Immediately probe live models and auth methods over ACP (cold start may take up to 25 s)
    probed = probe_acp_models(
        final_cmd,
        Path(data_dir) / "tmp" / f"probe-{kind}",
        env=child_env(python=False, bytecode=True, keep_prefixes=meta["keep_env_prefixes"]),
        timeout_s=30.0,
    )
    info = {
        "kind": kind,
        "registry_id": reg_id,
        "version": version,
        "method": install_method,
        "command": final_cmd,
        "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "models": catalog_models(kind, probed.get("models") or []),
        "auth_methods": probed.get("auth_methods") or [],
        "needs_auth": bool(probed.get("needs_auth")),
    }
    _save_install_meta(target, info)
    return {
        "ok": True,
        "kind": kind,
        "version": version,
        "method": install_method,
        "command": final_cmd,
        "models": info["models"],
        "auth_methods": info["auth_methods"],
        "needs_auth": info["needs_auth"],
        "probe_error": probed.get("error") or "",
        "detail": (
            f"Установлен {meta['label']} v{version}"
            + (f", моделей: {len(info['models'])}" if info["models"] else "")
            + (" (нужен вход)" if info["needs_auth"] else "")
        ),
    }


def authenticate_provider(data_dir: Path, kind: str, *, method_id: str = "") -> dict:
    """Выполнить ACP-авторизацию установленного провайдера и обновить кэш моделей в install.json."""
    meta = INSTALLABLE_PROVIDERS.get(kind)
    info = managed_info(data_dir, kind)
    if meta is None or info is None:
        raise InstallError(f"провайдер «{kind}» не установлен через менеджер Apogeus")
    res = acp_authenticate(
        [str(x) for x in info["command"]],
        Path(data_dir) / "tmp" / f"auth-{kind}",
        method_id=method_id,
        env=child_env(python=False, bytecode=True, keep_prefixes=meta["keep_env_prefixes"]),
        timeout_s=120.0,
    )
    if res["ok"]:
        res["models"] = catalog_models(kind, res.get("models") or [])
        res["options"] = catalog_options(kind, res.get("options") or [])
        info["models"] = res["models"] or catalog_models(kind, info.get("models") or [])
        info["auth_methods"] = res.get("auth_methods") or info.get("auth_methods") or []
        info["needs_auth"] = False
        _save_install_meta(provider_dir(data_dir, kind), info)
    return res


def uninstall_provider(data_dir: Path, kind: str) -> dict:
    if kind not in INSTALLABLE_PROVIDERS:
        raise InstallError(f"удаление не поддерживается для «{kind}»")
    target = provider_dir(data_dir, kind)
    if target.is_symlink():
        raise InstallError(f"каталог провайдера «{kind}» является символической ссылкой")
    removed = target.exists()
    if removed:
        if not _is_ordinary_dir(target):
            raise InstallError(f"каталог провайдера «{kind}» не является обычной папкой")
        shutil.rmtree(target, ignore_errors=True)
    return {"ok": True, "kind": kind, "removed": removed}
