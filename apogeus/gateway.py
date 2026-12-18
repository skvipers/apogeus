"""Шлюз наружу: единственный путь в сеть для каналов и модулей (ARCHITECTURE §5).

- белый список хостов на вызывающего;
- секреты подставляет сам шлюз по плейсхолдеру {secret:NAME}; вызывающий их не видит;
- если значение секрета встречается в запросе в открытом виде — запрос блокируется;
- журнал без тел запросов, query-строк и секретов.
"""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import re
import socket
import ssl
import threading
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SECRET_RE = re.compile(r"\{secret:([A-Za-z0-9_]+)\}")
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
MAX_REDIRECTS = 5
REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
SENSITIVE_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})


def _norm_host(host: str) -> str:
    return str(host).strip().lower()


def _build_opener() -> urllib.request.OpenerDirector:
    """HTTP/HTTPS opener без автоматических редиректов и без file/ftp/data-обработчиков."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler(),
        urllib.request.UnknownHandler(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


_OPENER = _build_opener()


class GatewayError(Exception):
    pass


class Blocked(GatewayError):
    pass


class _PublicHTTPS(http.client.HTTPSConnection):
    """Connect only to a checked public address. TLS still verifies the original DNS name."""

    def connect(self):
        addresses = socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)
        public = []
        for _, _, _, _, address in addresses:
            ip = ipaddress.ip_address(address[0])
            if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback
                    or ip.is_link_local or (ip.version == 6 and
                    (ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip not in ipaddress.ip_network("2000::/3")))):
                raise Blocked("Публичный источник недоступен по этому адресу.")
            public.append(str(ip))
        if not public:
            raise Blocked("Публичный адрес не найден.")
        # A numeric address avoids a second hostname lookup between validation and connect.
        address = next((ip for ip in public if ":" not in ip), public[0])
        sock = socket.create_connection((address, 443), timeout=self.timeout)
        try:
            self.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise


def load_secrets(secrets_dir: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not secrets_dir.is_dir():
        return out
    for f in sorted(secrets_dir.glob("*.env")):
        for line in f.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"')
    return out


_secret_file_lock = threading.Lock()


def save_messenger_token(directory: Path, token: str, channel="telegram"):
    """Обновить эффективное определение токена, сохранив прочие ключи файла."""
    patterns = {"telegram": r"[0-9]{1,20}:[A-Za-z0-9_-]{20,128}", "discord": r"[A-Za-z0-9._-]{20,256}"}
    if not re.fullmatch(patterns[channel], token):
        raise ValueError("invalid_bot_token")
    with _secret_file_lock:
        _save_secret(directory, channel.upper() + "_TOKEN", token, f"{channel}.env")


def _save_secret(directory: Path, name: str, value: str, filename: str):
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / filename
    key = re.compile(rf"(?m)^[ \t]*{name}[ \t]*=.*$")
    for path in reversed(sorted(directory.glob("*.env"))):
        if key.search(path.read_text(encoding="utf-8-sig")):
            target = path
            break
    content = target.read_text(encoding="utf-8-sig") if target.exists() else ""
    line = name + "=" + value
    content = key.sub(line, content) if key.search(content) else content.rstrip() + "\n" + line + "\n"
    with tempfile.NamedTemporaryFile(dir=directory, delete=False, mode="w", encoding="utf-8") as f:
        tmp = Path(f.name)
    try:
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)


class Gateway:
    _write_lock = threading.Lock()

    @classmethod
    def messenger_setup(cls, cfg, token="", channel="telegram"):
        keys = load_secrets(cfg.secrets_dir)
        if token:
            keys[channel.upper() + "_TOKEN"] = token
        return cls(keys, cfg.get("gateway.allow"), cfg.data_dir / "logs/gateway.jsonl",
                   log_max_bytes=cfg.get("gateway.log_max_bytes", 5242880),
                   secret_allow=cfg.get("gateway.secret_allow"))

    def __init__(self, secrets: dict[str, str], allow: dict[str, list[str]], log_path: Path | None, *,
                 log_max_bytes=5 * 1024 * 1024,
                 secret_allow: dict[str, dict[str, list[str]]] | None = None):
        self._secrets = {k: v for k, v in (secrets or {}).items() if v}
        self._allow = {
            k: {_norm_host(h) for h in v if _norm_host(h)}
            for k, v in (allow or {}).items()
            if isinstance(v, (list, set, tuple))
        }
        self._configured_hosts = {k: frozenset(v) for k, v in self._allow.items()}
        self._secret_allow: dict[str, dict[str, set[str]]] = {}
        for caller, mapping in (secret_allow or {}).items():
            if not isinstance(mapping, dict):
                continue
            for secret_name, hosts in mapping.items():
                if isinstance(hosts, (list, set, tuple)):
                    self.allow_secret(caller, secret_name, hosts)
        self._log_path = log_path
        self._log_lock = threading.Lock()
        self._skipped = 0
        self._next_report = 0.0
        self._log_max_bytes = int(log_max_bytes)

    def allow(self, caller: str, hosts: list[str]):
        self._allow.setdefault(caller, set()).update(_norm_host(h) for h in hosts if _norm_host(h))

    def set_module_hosts(self, mid: str, hosts: list[str] | None):
        caller = f"module.{mid}"
        if hosts is None:
            self._allow.pop(caller, None)
        else:
            self._allow[caller] = set(self._configured_hosts.get(caller, ())) | {
                _norm_host(host) for host in hosts if _norm_host(host)
            }

    def allow_secret(self, caller: str, secret: str, hosts: list[str] | set[str] | tuple[str, ...]):
        cleaned = {_norm_host(h) for h in hosts if _norm_host(h)}
        self._secret_allow.setdefault(caller, {}).setdefault(secret, set()).update(cleaned)

    def _secret_allowed(self, caller: str, secret: str, host: str) -> bool:
        return host in self._secret_allow.get(caller, {}).get(secret, set())

    def account_fingerprint(self, secret: str, recipient) -> str:
        """Ключ очереди по публичному префиксу токена и адресату."""
        public_id = self._secrets.get(secret, "").partition(":")[0]
        return hashlib.sha256(f"{public_id}:{recipient}".encode()).hexdigest()

    def save_tmdb_key(self, directory: Path, value: str) -> None:
        if not isinstance(value, str) or not re.fullmatch(r"[a-fA-F0-9]{32}", value):
            raise ValueError("invalid_tmdb_key")
        with _secret_file_lock:
            _save_secret(directory, "TMDB_API_KEY", value, "tmdb.env")
            self._secrets = {**self._secrets, "TMDB_API_KEY": value}

    def has_secret(self, name: str) -> bool:
        return name in self._secrets

    # --- validation ---
    def _check_no_plain_secrets(self, *parts: str):
        for name, value in self._secrets.items():
            if len(value) < 6:
                continue
            for p in parts:
                if isinstance(p, str) and p and (value in p or value in urllib.parse.unquote(p)):
                    raise Blocked(f"в запросе открытое значение секрета {name}")

    def _validate_url(self, caller: str, url: str, *, require_https: bool = False) -> tuple[str, str, int | None, urllib.parse.SplitResult]:
        if not isinstance(url, str) or not url or any(ord(c) <= 0x20 or ord(c) == 0x7f for c in url):
            raise Blocked(f"{caller}: недопустимый URL")
        try:
            parsed = urllib.parse.urlsplit(url)
        except ValueError:
            raise Blocked(f"{caller}: недопустимый URL") from None
        scheme = parsed.scheme.lower()
        if SECRET_RE.search(parsed.scheme) or SECRET_RE.search(parsed.netloc):
            raise Blocked(f"{caller}: секрет в схеме или хосте запрещён")
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc or "\\" in parsed.netloc:
            raise Blocked(f"{caller}: недопустимый authority в URL")
        try:
            port = parsed.port
        except ValueError:
            raise Blocked(f"{caller}: недопустимый порт в URL") from None
        host = (parsed.hostname or "").lower()
        if scheme not in ("https", "http"):
            raise Blocked(f"{caller}: схема {scheme or '(пусто)'} не разрешена")
        if require_https and scheme != "https":
            raise Blocked(f"{caller}: разрешён только https")
        if scheme == "http" and host not in LOOPBACK_HOSTS:
            raise Blocked(f"{caller}: http разрешён только для localhost")
        if not host or host not in self._allow.get(caller, set()):
            raise Blocked(f"{caller}: хост {host} не в белом списке")
        return scheme, host, port, parsed

    def _substitute(self, text: str) -> str:
        def repl(m):
            name = m.group(1)
            if name not in self._secrets:
                raise GatewayError(f"нет секрета {name}")
            return self._secrets[name]
        return SECRET_RE.sub(repl, text)

    def _open(self, req: urllib.request.Request, timeout: float):
        return _OPENER.open(req, timeout=timeout)

    def _rotate_log(self):
        path = self._log_path
        if self._log_max_bytes <= 0 or not path.exists() or path.stat().st_size < self._log_max_bytes:
            return
        # Single atomic step: if an archive is locked on Windows, both the log and archives stay intact.
        archives = [path.with_suffix(f".{index}.jsonl") for index in (1, 2, 3)]
        target = next((archive for archive in archives if not archive.exists()), None)
        if target is None:
            target = min(archives, key=lambda archive: archive.stat().st_mtime_ns)
        path.replace(target)

    def _log(self, rec: dict):
        if not self._log_path:
            return
        for attempt in range(3):
            try:
                with self._write_lock:
                    self._rotate_log()
                    self._log_path.parent.mkdir(parents=True, exist_ok=True)
                    with self._log_path.open("a", encoding="utf-8") as f:
                        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                break
            except PermissionError:
                if attempt < 2:
                    time.sleep(0.05)
                    continue
            except OSError:
                pass
            with self._log_lock:
                self._skipped += 1
            break

        with self._log_lock:
            now = time.monotonic()
            if not self._skipped or now < self._next_report:
                return
            self._next_report = now + 3600
            try:
                with self._log_path.with_name("service.log").open("a", encoding="utf-8") as f:
                    f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} gateway log: пропущено {self._skipped} записей\n")
            except OSError:
                return
            self._skipped = 0

    def public_target(self, url: str) -> urllib.parse.SplitResult:
        """Validate before showing a one-time approval. No DNS, credentials or substitutions."""
        if (not isinstance(url, str) or not 1 <= len(url) <= 1500 or not url.isascii()
                or not url.isprintable() or re.search(r'[ <>"\\#{}`]|%(?![0-9a-fA-F]{2})', url)):
            raise Blocked("Нужен корректный публичный HTTPS-адрес.")
        try:
            parsed = urllib.parse.urlsplit(url)
            host = parsed.hostname or ""
        except ValueError:
            raise Blocked("Недопустимый адрес.") from None
        if (parsed.scheme != "https" or parsed.netloc.lower() not in (host, host + ":443")
                or len(host) > 253 or not re.fullmatch(
                    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
                or host.endswith((".localhost", ".local", ".internal", ".home.arpa"))):
            raise Blocked("Нужен публичный домен HTTPS без логина и нестандартного порта.")
        decoded = urllib.parse.unquote(url)
        if (not decoded.isprintable() or "{secret:" in decoded.lower()
                or any(re.search(r"token|secret|passw|key|auth|signature|^sig$", name, re.I)
                       for name, _ in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))):
            raise Blocked("Параметры авторизации и секреты запрещены.")
        self._check_no_plain_secrets(url)
        return parsed

    def public_get(self, url: str) -> bytes:
        """One approved GET only. Do not extend any caller's persistent host permissions."""
        parsed = self.public_target(url)
        rec = dict(ts=round(time.time(), 3), caller="core.public_data", method="GET",
                   host=parsed.hostname, path="[public data]", bytes_out=0, status="error")
        connection = _PublicHTTPS(parsed.hostname, timeout=12)
        limit = 1024 * 1024
        try:
            target = parsed.path or "/"
            if parsed.query:
                target += "?" + parsed.query
            connection.request("GET", target, headers={"Accept": "application/json, text/csv",
                                                       "User-Agent": "Apogeus/1.0"})
            with connection.getresponse() as response:
                rec["status"] = response.status
                if response.status != 200:
                    raise GatewayError(f"Источник ответил HTTP {response.status}.")
                if response.getheader("Content-Encoding", "identity").lower() != "identity":
                    raise GatewayError("Сжатый ответ не поддерживается.")
                body = response.read(limit + 1)
                rec["bytes_in"] = len(body)
                if len(body) > limit:
                    raise GatewayError("Ответ больше 1 МиБ. Сузь запрос.")
                return body
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise GatewayError(f"Не удалось получить данные ({type(exc).__name__}).") from None
        finally:
            connection.close()
            self._log(rec)

    # --- request ---
    def request(self, caller: str, method: str, url: str, *, json_body=None, data: bytes | None = None,
                headers: dict | None = None, timeout: float = 30, read_limit: int | None = None) -> tuple[int, bytes]:
        raw_headers = dict(headers or {})
        clean_headers: dict[str, str] = {}
        for k, v in raw_headers.items():
            ks, vs = str(k), str(v)
            if any(c in "\r\n\x00" for c in ks) or any(c in "\r\n\x00" for c in vs):
                raise Blocked(f"{caller}: недопустимый заголовок")
            if SECRET_RE.search(ks):
                raise Blocked(f"{caller}: секрет в имени заголовка запрещён")
            clean_headers[ks] = vs
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            clean_headers.setdefault("Content-Type", "application/json; charset=utf-8")
        body_text = data.decode("utf-8", "replace") if data else ""
        self._check_no_plain_secrets(url, body_text, *clean_headers.keys(), *clean_headers.values())

        try:
            parsed_raw = urllib.parse.urlsplit(url) if isinstance(url, str) else urllib.parse.urlsplit("")
            raw_host = (parsed_raw.hostname or "").lower()
            raw_path = SECRET_RE.sub(r"{secret:\1}", parsed_raw.path)
        except ValueError:
            raw_host, raw_path = "", ""
        rec = {"ts": round(time.time(), 3), "caller": caller, "method": method, "host": raw_host,
               "path": raw_path, "bytes_out": len(data or b"")}

        def next_hop(code: int, location: str, cur_url: str, cur_method: str, cur_data: bytes | None,
                     cur_headers: dict[str, str], cur_scheme: str, cur_host: str, cur_port: int | None,
                     redirects: int, used_secrets: set[str]):
            if redirects >= MAX_REDIRECTS:
                raise Blocked(f"{caller}: слишком много редиректов")
            if not isinstance(location, str) or any(c in "\r\n\x00" for c in location):
                raise Blocked(f"{caller}: недопустимый заголовок Location")
            next_url = urllib.parse.urljoin(cur_url, location.strip())
            next_scheme, next_host, next_port, _ = self._validate_url(
                caller, next_url, require_https=(cur_scheme == "https"),
            )
            same_origin = (next_scheme, next_host, next_port) == (cur_scheme, cur_host, cur_port)
            if used_secrets:
                if not same_origin:
                    raise Blocked(f"{caller}: редирект с секретом на {next_host} запрещён")
                for secret_name in sorted(used_secrets):
                    if not self._secret_allowed(caller, secret_name, next_host):
                        raise Blocked(f"{caller}: секрет {secret_name} не разрешён для {next_host}")
            elif not same_origin:
                cur_headers = {k: v for k, v in cur_headers.items() if k.lower() not in SENSITIVE_HEADERS}
            if code == 303 or (code in (301, 302) and cur_method.upper() == "POST"):
                cur_method = "GET"
                cur_data = None
                cur_headers = {k: v for k, v in cur_headers.items() if k.lower() not in ("content-type", "content-length")}
            return next_url, cur_method, cur_data, cur_headers, next_scheme, next_host, next_port, redirects + 1

        try:
            scheme, host, port, _parsed = self._validate_url(caller, url)
            rec["host"] = host

            used_secrets = set(SECRET_RE.findall(url))
            for v in clean_headers.values():
                used_secrets.update(SECRET_RE.findall(v))
            if used_secrets:
                if scheme != "https":
                    raise Blocked(f"{caller}: передача секретов разрешена только по https")
                for secret_name in sorted(used_secrets):
                    if not self._secret_allowed(caller, secret_name, host):
                        raise Blocked(f"{caller}: секрет {secret_name} не разрешён для {host}")

            real_url = self._substitute(url)
            real_headers = {k: self._substitute(v) for k, v in clean_headers.items()}
            if used_secrets:
                if any(c in "\r\n\x00" for v in real_headers.values() for c in v):
                    raise Blocked(f"{caller}: подстановка секрета дала недопустимый заголовок")
                real_scheme, real_host, real_port, _ = self._validate_url(caller, real_url, require_https=True)
                if (real_scheme, real_host, real_port) != (scheme, host, port):
                    raise Blocked(f"{caller}: подстановка секрета изменила назначение запроса")

            cur_url, cur_method, cur_data = real_url, method, data
            cur_headers = dict(real_headers)
            cur_scheme, cur_host, cur_port = scheme, host, port
            redirects = 0

            while True:
                req = urllib.request.Request(cur_url, data=cur_data, method=cur_method, headers=cur_headers)
                try:
                    with self._open(req, timeout=timeout) as resp:
                        resp_headers = getattr(resp, "headers", None)
                        location = resp_headers.get("Location") if resp_headers is not None else None
                        if resp.status in REDIRECT_CODES and location:
                            (cur_url, cur_method, cur_data, cur_headers,
                             cur_scheme, cur_host, cur_port, redirects) = next_hop(
                                resp.status, location, cur_url, cur_method, cur_data, cur_headers,
                                cur_scheme, cur_host, cur_port, redirects, used_secrets,
                            )
                            continue
                        body = resp.read() if read_limit is None else resp.read(read_limit)
                        rec.update(status=resp.status, bytes_in=len(body))
                        return resp.status, body
                except urllib.error.HTTPError as e:
                    location = e.headers.get("Location") if e.headers else None
                    if e.code in REDIRECT_CODES and location:
                        e.close()
                        (cur_url, cur_method, cur_data, cur_headers,
                         cur_scheme, cur_host, cur_port, redirects) = next_hop(
                            e.code, location, cur_url, cur_method, cur_data, cur_headers,
                            cur_scheme, cur_host, cur_port, redirects, used_secrets,
                        )
                        continue
                    try:
                        body = e.read() if read_limit is None else e.read(read_limit)
                    finally:
                        e.close()
                    rec.update(status=e.code, bytes_in=len(body))
                    return e.code, body
        except Blocked:
            rec["status"] = "blocked"
            raise
        except GatewayError:
            rec.setdefault("status", "error")
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            # str(e) may contain a URL with a substituted secret — never log it
            rec.update(status="error", error=type(e).__name__)
            raise GatewayError(f"{caller}: {type(e).__name__} при обращении к {rec['host']}") from None
        finally:
            self._log(rec)
