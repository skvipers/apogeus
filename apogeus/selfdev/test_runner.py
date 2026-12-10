"""Run candidate tests in an opt-in, local Docker Desktop Linux container."""
from __future__ import annotations

import collections
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path

ENGINE = "npipe:////./pipe/dockerDesktopLinuxEngine"
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")
OMIT = {".git", ".prod", ".preview", "__pycache__", ".venv", "venv", ".ssh", ".aws", ".azure", ".gnupg",
        ".docker", ".kube", "secrets", "credentials", ".git-credentials", ".netrc", "_netrc", ".npmrc", ".pypirc"}
LOCAL_CREDENTIAL = re.compile(r"(?:^\.env(?:[._-]|$)|^id_(rsa|ed25519|dsa|ecdsa)(?:\.|$)|\.(env|key|pem|pfx|p12)$)")
MAX_SOURCE = 250 * 1024 * 1024
MAX_FILES = 20_000
CONTROL_TIMEOUT = 15
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
COPY_AND_RUN = """
import os, shutil, subprocess, sys
shutil.copytree('/source', '/tmp/project')
os.chdir('/tmp/project')
try:
    code = subprocess.run([sys.executable, *sys.argv[2:]], timeout=float(sys.argv[1])).returncode
except subprocess.TimeoutExpired:
    code = 124
raise SystemExit(code)
"""


class RunnerUnavailable(RuntimeError):
    """The candidate was not verified using the requested test environment."""


def docker_exe() -> Path | None:
    if os.name != "nt":
        return None
    path = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Docker/Docker/resources/bin/docker.exe"
    return path if path.is_file() else None


def copy_source(source: Path, dest: Path):
    """Materialize plain source data. Docker never receives the original path."""
    remaining_bytes, remaining_entries = MAX_SOURCE, MAX_FILES

    def raise_walk_error(error):
        raise error

    for root, dirs, files in os.walk(source, followlinks=False, onerror=raise_walk_error):
        current = Path(root)
        dirs[:] = [name for name in dirs if name.casefold() not in OMIT]
        files = [name for name in files if name.casefold() not in OMIT and not LOCAL_CREDENTIAL.search(name.casefold())]
        for name in dirs + files:
            p = current / name
            info = p.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise RunnerUnavailable("изолированный прогон не принимает ссылки и точки повторной обработки")
            remaining_entries -= 1
            if remaining_entries < 0:
                raise RunnerUnavailable("слишком много файлов для изолированного прогона")
            target = dest / p.relative_to(source)
            if stat.S_ISDIR(info.st_mode):
                target.mkdir()
                continue
            if not stat.S_ISREG(info.st_mode):
                raise RunnerUnavailable("изолированный прогон принимает только обычные файлы")
            remaining_bytes -= info.st_size
            if remaining_bytes < 0:
                raise RunnerUnavailable("копия для изолированного прогона превышает 250 МБ")
            shutil.copyfile(p, target)


def docker_control(args: list[str], env: dict[str, str], cwd: Path) -> str:
    result = subprocess.run(args, capture_output=True, stdin=subprocess.DEVNULL, cwd=cwd, env=env,
                            timeout=CONTROL_TIMEOUT, creationflags=NO_WINDOW)
    if result.returncode:
        raise RunnerUnavailable(f"локальный Docker не выполнил операцию ({result.returncode})")
    return result.stdout.decode("utf-8", "replace").strip()


def container_output(args: list[str], env: dict[str, str], cwd: Path, timeout: float) -> tuple[bool, str]:
    """Keep a small tail while draining the attach stream without filling the disk."""
    chunks: collections.deque[bytes] = collections.deque(maxlen=16)
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          cwd=cwd, env=env, creationflags=NO_WINDOW) as proc:
        def drain():
            while block := proc.stdout.read1(4096):
                chunks.append(block)

        reader = threading.Thread(target=drain, daemon=True, name="isolated-test-output")
        reader.start()
        expired = False
        try:
            proc.wait(timeout=max(0, timeout))
        except subprocess.TimeoutExpired:
            expired = True
            proc.kill()
            proc.wait(timeout=5)
        reader.join(timeout=5)
    return expired, b"".join(chunks).decode("utf-8", "replace")


@dataclass(frozen=True)
class ProjectTestRunner:
    required: bool = False
    image: str = ""

    @classmethod
    def from_config(cls, settings) -> ProjectTestRunner:
        if not isinstance(settings, dict):
            return cls(required=True)
        return cls(required=settings.get("require_isolated_tests", False) is not False,
                   image=settings.get("test_image", ""))

    def problem(self) -> str | None:
        if not self.required:
            return None
        if not isinstance(self.image, str) or not IMAGE_ID.fullmatch(self.image):
            return "для изолированных тестов укажи execution.test_image (локальный ID образа sha256:…)"
        if docker_exe() is None:
            return "Docker Desktop для изолированных тестов недоступен"
        return None

    def run(self, command: list, source: Path, timeout: float) -> tuple[int | None, str]:
        """Return the exit code and bounded output. None represents a timeout."""
        if not self.required:
            raise RunnerUnavailable("изолированный прогон не настроен")
        if problem := self.problem():
            raise RunnerUnavailable(problem)
        if not all(isinstance(a, str) for a in command) or command[:2] != ["python", "-m"] or len(command) < 3:
            raise RunnerUnavailable("изолированный прогон поддерживает только python -m unittest или pytest")
        if command[2] not in {"unittest", "pytest"}:
            raise RunnerUnavailable("изолированный прогон поддерживает только python -m unittest или pytest")
        exe = docker_exe()
        if exe is None:
            raise RunnerUnavailable("Docker Desktop для изолированных тестов недоступен")
        try:
            return self._run(exe, command[1:], source, timeout)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise RunnerUnavailable(f"сбой изолированного прогона ({type(e).__name__})") from None

    def _run(self, exe: Path, args: list[str], source: Path, timeout: float) -> tuple[int | None, str]:
        with tempfile.TemporaryDirectory(prefix="apogeus-tests-") as tmp:
            root = Path(tmp)
            snapshot = root / "source"
            snapshot.mkdir()
            config = root / "docker-config"
            config.mkdir()
            if "," in str(snapshot):
                raise RunnerUnavailable("путь к временной папке изолированных тестов содержит запятую")
            env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP"}}
            docker = [str(exe), "--config", str(config), "--host", ENGINE]
            try:
                image = docker_control([*docker, "image", "inspect", "--format", "{{.Os}} {{len .Config.Volumes}}",
                                        self.image], env, root)
            except RunnerUnavailable as e:
                raise RunnerUnavailable("локальный Docker Desktop или указанный образ недоступен") from e
            if image != "linux 0":
                raise RunnerUnavailable("для изолированных тестов нужен локальный Linux-образ Python без томов")
            copy_source(source.resolve(strict=True), snapshot)
            name = f"apogeus-tests-{uuid.uuid4().hex}"
            create = [*docker, "create", "--name", name, "--pull", "never", "--network", "none", "--read-only",
                      "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "65534:65534",
                      "--pids-limit", "96", "--cpus", "2", "--memory", "1536m", "--memory-swap", "1536m",
                      "--ipc", "private", "--init", "--log-driver", "none", "--tmpfs",
                      "/tmp:rw,exec,nosuid,nodev,size=768m,mode=1777", "--mount",
                      f"type=bind,source={snapshot},target=/source,readonly", "--env", "HOME=/tmp",
                      "--env", "PYTHONUTF8=1", "--env", "PYTHONDONTWRITEBYTECODE=1", "--entrypoint", "python",
                      self.image, "-I", "-c", COPY_AND_RUN, str(timeout), *args]
            created = False
            try:
                docker_control(create, env, root)
                created = True
                expired, output = container_output([*docker, "start", "--attach", name], env, root, timeout)
                if expired:
                    return None, ""
                state = docker_control([*docker, "inspect", "--format", "{{.State.Status}} {{.State.ExitCode}}",
                                        name], env, root)
                match = re.fullmatch(r"exited ([0-9]+)", state)
                if not match:
                    raise RunnerUnavailable("Docker не подтвердил завершение изолированных тестов")
                code = int(match[1])
                return (None, "") if code == 124 else (code, output)
            finally:
                try:
                    docker_control([*docker, "rm", "--force", "--volumes", name], env, root)
                except (RunnerUnavailable, OSError, subprocess.TimeoutExpired) as e:
                    if created:
                        raise RunnerUnavailable("Docker не подтвердил удаление контейнера тестов") from e
                    # Create could have failed before registering the container. Keep the original error.
