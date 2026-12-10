"""Выкатка тега в prod (ARCHITECTURE §8). Запускает владелец (или помощник после его «да»).

python tools/deploy.py --home <дом> --tag v0.1.0 [--wait]

1. Тег → чистая копия кода (git archive) во временную папку.
2. Тесты на этой копии. Не прошли — выкатки нет.
3. Бэкап data/ в backups/ (хранятся последние 5). Без виртуальных окружений и файлов > 100 МБ:
   их не восстановить копированием, а копия шла дольше таймаута /ship (19.11: 88 тыс. файлов venv + модель 9 ГБ).
4. deploy.json: current остаётся проверенным, pending содержит кандидата и параметры отката.
Дальше работает сторож: перезапуск, проверка здоровья, откат при неудаче.
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))  # Installed deploy.py runs under python -I
from apogeus.runtime.childenv import child_env
from apogeus.selfdev.test_runner import ProjectTestRunner, RunnerUnavailable

KEEP_BACKUPS = 5
BIG_FILE = 100 * 1024 * 1024  # Models and engines are reinstalled by modules — exclude from backup
TEST_COMMAND = ["python", "-m", "unittest", "discover", "-s", "tests"]
HEALTH_PROTOCOL = 2
WAIT_TIMEOUT_S = 510  # Up to 240 s for candidate probation plus 240 s to verify rollback
SUPERVISOR_MARKER_AGE_S = 20


def sh(args, cwd=REPO, **kw) -> subprocess.CompletedProcess:
    # Child Python writes to pipes in console encoding — force UTF-8 so test output stays readable;
    # strip secrets from the inherited environment for git and candidate release tests.
    extra = kw.pop("env", None)
    env = child_env({"PYTHONUTF8": "1", **(extra or {})})
    return subprocess.run(args, cwd=cwd, capture_output=True, env=env, **kw)


def read_state(home: Path) -> dict:
    p = home / "deploy.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def write_state(home: Path, st: dict):
    p = home / "deploy.json"
    tmp = p.with_suffix(".deploy.tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    for attempt in range(5):
        try:
            tmp.replace(p)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05)


def extract(tag: str, dest: Path, *, repo: Path = REPO):
    r = sh(["git", "archive", "--format=tar", tag], cwd=repo)
    if r.returncode != 0:
        raise SystemExit(f"git archive {tag}: {r.stderr.decode('utf-8', 'replace').strip()}")
    if dest.exists():
        shutil.rmtree(dest)  # Leftover temp directory from a prior failed attempt
    dest.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tar:
        tar.extractall(dest, filter="data")


STAMP = ".commit"  # Records which commit the release directory was built from


def set_aside_stale(home: Path, rel: Path, sha: str, *, replace_existing: bool = False) -> Path | None:
    """Папка релиза от другого коммита — откладываем (не удаляем), иначе выкатится чужой код без тестов.
    Было 19–20.11: зависшая попытка №111 оставила releases/v0.8.97 и v0.8.98, №114 под тем же номером
    выкатывал бы код №111."""
    if not rel.exists():
        return None
    stamp = rel / STAMP
    if not replace_existing and stamp.exists() and stamp.read_text(encoding="utf-8").strip() == sha:
        return None
    aside = home / "releases" / f".stale-{rel.name}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
    rel.rename(aside)
    return aside


def backup(home: Path, tag: str) -> Path | None:
    data = home / "data"
    if not data.exists():
        return None
    root = home / "backups"
    dest = root / f"{time.strftime('%Y%m%d-%H%M%S')}-before-{tag}"
    skipped = []
    base = shutil.ignore_patterns("tmp", "*.tmp")

    def ignore(d, names):
        out = set(base(d, names))
        for n in names:
            if n in out:
                continue
            f = os.path.join(d, n)
            try:
                if os.path.isdir(f) and os.path.isfile(os.path.join(f, "pyvenv.cfg")):
                    out.add(n)
                    skipped.append(f"venv  {os.path.relpath(f, data)}")
                elif os.path.isfile(f) and os.path.getsize(f) > BIG_FILE:
                    out.add(n)
                    skipped.append(f"{os.path.getsize(f) // 2**20} МБ  {os.path.relpath(f, data)}")
            except OSError:
                pass  # File vanished during walk — let copytree handle it
        return out

    t0 = time.time()
    shutil.copytree(data, dest, ignore=ignore)
    if skipped:
        (dest / "SKIPPED.txt").write_text("Не скопировано (ставится заново модулем):\n" + "\n".join(skipped) + "\n",
                                          encoding="utf-8")
    print(f"Бэкап: {time.time() - t0:.0f} с, пропущено {len(skipped)} (список в SKIPPED.txt)", flush=True)
    olds = sorted(p for p in root.iterdir() if p.is_dir())
    for old in olds[:-KEEP_BACKUPS]:
        shutil.rmtree(old)
    return dest


@contextlib.contextmanager
def deployment_lock(home: Path):
    with (home / ".deploy.lock").open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("Другая команда deploy уже готовит выкатку.") from None
        yield


def revision(repo: Path, tag: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", tag):
        raise ValueError("Имя тега должно быть одним компонентом пути.")
    r = sh(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}"], cwd=repo)
    if r.returncode != 0:
        raise ValueError(f"Не найден коммит тега {tag}.")
    return r.stdout.decode("ascii").strip()


def config_text(home: Path) -> bytes:
    try:
        return (home / "config" / "apogeus.toml").read_bytes()
    except FileNotFoundError:
        return b""


def secret_presence(home: Path) -> set[str]:
    present = set()
    for path in sorted((home / "secrets").glob("*.env")):
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line.startswith("#") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            if value.strip().strip('"'):
                present.add(name.strip())
            else:
                present.discard(name.strip())
    return present


def check_config(home: Path, config: dict, provider: str):
    provider_cfg = config.get("provider", {})
    telegram = config.get("telegram", {})
    secrets = secret_presence(home)
    if provider == "claude_code":
        explicit = provider_cfg.get("claude_path")
        vscode = Path.home() / ".vscode" / "extensions"
        if explicit and not (Path(explicit).is_file() or shutil.which(explicit)):
            raise ValueError("Не найден provider.claude_path.")
        if not explicit and not shutil.which("claude") and not any(
            vscode.glob("anthropic.claude-code-*/resources/native-binary/claude*.exe")
        ):
            raise ValueError("Не найден Claude Code для выбранного провайдера.")
    if provider == "codex":
        explicit = provider_cfg.get("codex_path")
        appdata = os.environ.get("APPDATA")
        npm = Path(appdata) / "npm" / "node_modules" / "@openai" / "codex" if appdata else None
        installed = shutil.which("codex.exe") or (npm and any(
            npm.glob("node_modules/@openai/codex-win32-*/vendor/*/bin/codex.exe")
        ))
        if not (Path(explicit).is_file() if explicit else installed):
            raise ValueError("Не найден исполняемый файл Codex для выбранного провайдера.")
    if provider == "openai" and "OPENAI_API_KEY" not in secrets:
        raise ValueError("Не задан OPENAI_API_KEY.")
    if type(telegram.get("enabled", False)) is not bool:
        raise ValueError("telegram.enabled должен быть логическим значением.")
    if telegram.get("enabled"):
        owner = telegram.get("owner_chat_id")
        if "TELEGRAM_TOKEN" not in secrets or type(owner) is not int or owner == 0:
            raise ValueError("Telegram включён, но не задан TELEGRAM_TOKEN или owner_chat_id.")
        timeout = telegram.get("poll_timeout_s", 10)
        if type(timeout) is not int or timeout < 0:
            raise ValueError("telegram.poll_timeout_s должен быть неотрицательным целым числом.")


def launch_plan(rel: Path, sha: str, home: Path, cfg: dict, provider: str) -> dict:
    initializer = ast.parse((rel / "apogeus" / "__init__.py").read_text(encoding="utf-8"))
    info = {node.targets[0].id: node.value.value for node in initializer.body
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant)}
    providers_path = rel / "apogeus" / "llm" / "providers.py"
    if not providers_path.is_file():
        providers_path = rel / "apogeus" / "providers.py"
    providers = ast.parse(providers_path.read_text(encoding="utf-8"))
    factory = next((n for n in providers.body if isinstance(n, ast.FunctionDef) and n.name == "make_provider"), None)
    supported = set()
    if factory is not None:
        for node in ast.walk(factory):
            if (isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) and node.left.id == "kind"
                    and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq)
                    and isinstance(node.comparators[0], ast.Constant)):
                supported.add(node.comparators[0].value)
    if provider not in supported:
        raise ValueError(f"Релиз {rel.name} не поддерживает выбранный provider.kind ({provider}).")
    check_config(home, cfg, provider)
    if not isinstance(info.get("__version__"), str):
        raise ValueError(f"У релиза {rel.name} не указана версия.")
    telegram = cfg.get("telegram", {})
    telegram_required = telegram.get("enabled", False)
    return {"provider": provider, "sha": sha, "version": info["__version__"],
            "telegram_required": telegram_required,
            "telegram_poll_limit": telegram.get("poll_timeout_s", 10) + 30 if telegram_required else None,
            "delivery_protocol": info.get("DELIVERY_PROTOCOL", 0),
            "protocol": info.get("HEALTH_PROTOCOL", 1)}


def release_tests(home: Path, candidate: Path, *, runner: ProjectTestRunner | None = None) -> tuple[int | None, str]:
    if runner is None:
        config = tomllib.loads(config_text(home).decode("utf-8"))
        runner = ProjectTestRunner.from_config(config.get("execution", {}))
    if runner.required:
        return runner.run(TEST_COMMAND, candidate, 600)
    r = sh([sys.executable, *TEST_COMMAND[1:]], cwd=candidate, timeout=600)
    return r.returncode, r.stderr.decode("utf-8", "replace")


def require_supervisor(home: Path):
    try:
        marker = json.loads((home / ".supervisor.ready.json").read_text(encoding="utf-8"))
        installed = hashlib.sha256((home / "supervisor.py").read_bytes()).hexdigest()
        if (marker["protocol"] == HEALTH_PROTOCOL and marker["sha256"] == installed
                and 0 <= time.time() - marker["ts"] <= SUPERVISOR_MARKER_AGE_S):
            return
    except (OSError, ValueError, KeyError, TypeError):
        pass
    raise ValueError("Сторож не подтвердил протокол выкатки. Проверь установленный файл и перезапусти сторожа.")


def prepare(home: Path, repo: Path, args) -> str | None:
    tag = args.tag
    sha = revision(repo, tag)
    if args.commit and sha != args.commit:
        raise ValueError(f"Тег {tag} указывает на другой коммит.")
    state = read_state(home)
    if state.get("pending"):
        raise ValueError(f"Идёт выкатка {state['pending']['tag']} — дождись решения сторожа.")
    current = state.get("current")
    if current == tag:
        known_sha = (state.get("launch") or {}).get("sha")
        if known_sha and known_sha != sha:
            raise ValueError(f"Установленный {tag} собран из другого коммита.")
        print(f"{tag} уже в prod.")
        return None
    require_supervisor(home)

    raw_cfg = config_text(home)
    cfg = tomllib.loads(raw_cfg.decode("utf-8"))
    runner = ProjectTestRunner.from_config(cfg.get("execution", {}))
    if args.require_isolated_tests and not runner.required:
        runner = ProjectTestRunner(required=True, image=runner.image)
    if problem := runner.problem():
        raise RunnerUnavailable(problem)
    provider = cfg.get("provider", {}).get("kind", "claude_code")
    durable = (cfg.get("telegram", {}).get("durable_delivery") is True
               or (home / "data" / "state" / "telegram_delivery.sqlite3").exists())
    fallback = None
    if current:
        current_sha = revision(repo, current)
        if not args.force and sh(["git", "merge-base", "--is-ancestor", current_sha, sha], cwd=repo).returncode:
            raise ValueError(f"Тег {tag} не содержит текущий prod {current}. Слей их или укажи --force для отката.")
        rel = home / "releases" / current
        known_sha = (state.get("launch") or {}).get("sha", current_sha)
        if (known_sha != current_sha or not (rel / STAMP).is_file()
                or (rel / STAMP).read_text(encoding="utf-8").strip() != current_sha):
            raise ValueError(f"Не могу подтвердить коммит работающего релиза {current} для отката.")
        fallback_provider = args.fallback_provider or (state.get("launch") or {}).get("provider") or provider
        fallback = launch_plan(rel, current_sha, home, cfg, fallback_provider)
        if durable and fallback["delivery_protocol"] != 1:
            raise ValueError(f"Релиз отката {current} не поддерживает сохранённую очередь Telegram.")

    releases = home / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    rel = releases / tag
    previous = state.get("previous_launch") or {}
    selection = args.provider or (previous.get("provider") if state.get("previous") == tag else None) or provider
    with tempfile.TemporaryDirectory(prefix=".staging-", dir=releases) as stage:
        candidate = Path(stage) / tag
        extract(sha, candidate, repo=repo)
        launch = launch_plan(candidate, sha, home, cfg, selection)
        if durable and launch["delivery_protocol"] != 1:
            raise ValueError(f"Релиз {tag} не поддерживает сохранённую очередь Telegram.")
        if launch["protocol"] != HEALTH_PROTOCOL and not (args.force and tag == state.get("previous")):
            raise ValueError("Релиз не поддерживает проверку готовности. Старый протокол доступен для отката через --force.")
        print("Тесты релиза в изолированном контейнере…" if runner.required
              else "Тесты релиза от имени владельца (прежний режим)…", flush=True)
        started = time.monotonic()
        code, output = release_tests(home, candidate, runner=runner)
        print(f"Тесты релиза: {time.monotonic() - started:.0f} с", flush=True)
        if code != 0:
            print(output[-3000:] if code is not None else "Время тестов истекло.")
            raise ValueError(f"Тесты {tag} не прошли — выкатки нет.")
        # Publish a clean archive: tests may have mutated files inside their copy.
        ready = Path(stage) / "clean"
        extract(sha, ready, repo=repo)
        (ready / STAMP).write_text(sha, encoding="utf-8")
        aside = set_aside_stale(home, rel, sha, replace_existing=True)
        if aside:
            print(f"Прежняя папка релиза отложена в {aside.name}.", flush=True)
        try:
            ready.rename(rel)
        except OSError:
            if aside and not rel.exists():
                aside.rename(rel)
            raise
    b = backup(home, tag)
    print(f"Бэкап данных: {b}" if b else "Данных ещё нет — бэкап не нужен.")
    if read_state(home) != state or raw_cfg != config_text(home):
        raise ValueError("Состояние или конфиг изменились во время подготовки, повтори проверку.")
    if revision(repo, tag) != sha:
        raise ValueError(f"Тег {tag} перемещён во время подготовки.")
    require_supervisor(home)
    deploy_id = uuid.uuid4().hex
    state["pending"] = {"id": deploy_id, "tag": tag, "launch": launch, "fallback": fallback, "since": time.time()}
    write_state(home, state)
    print(f"{tag} передан сторожу. Итог — в data/logs/supervisor.log.")
    return deploy_id


def wait_result(home: Path, tag: str, deploy_id: str) -> int:
    deadline = time.monotonic() + WAIT_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            state = read_state(home)
        except (OSError, ValueError):
            time.sleep(1)
            continue
        result = state.get("result") or {}
        if result.get("id") == deploy_id:
            outcome = result["outcome"]
            if outcome == "deployed":
                print(f"{tag} в prod.")
                return 0
            if outcome == "rolled_back":
                print(f"Откат проверен: работает {result.get('current')}.")
            else:
                print(f"{tag} не прошёл, восстановление не подтверждено. См. supervisor.log.")
            return 1
        time.sleep(1)
    print("Нет решения сторожа для этой выкатки. Проверь data/logs/supervisor.log.")
    return 2


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", required=True)
    ap.add_argument("--repo", type=Path, default=REPO)
    ap.add_argument("--tag", required=True)
    ap.add_argument("--commit", help="ожидаемый полный SHA тега")
    ap.add_argument("--provider", help="закрепить provider.kind для кандидата")
    ap.add_argument("--fallback-provider", help="закрепить provider.kind для отката на текущий релиз")
    ap.add_argument("--require-isolated-tests", action="store_true", help="потребовать изолированные тесты")
    ap.add_argument("--wait", action="store_true", help="дождаться решения сторожа")
    ap.add_argument("--force", action="store_true", help="разрешить намеренный откат с текущего prod")
    args = ap.parse_args()
    home = Path(args.home).resolve()
    try:
        with deployment_lock(home):
            deploy_id = prepare(home, args.repo.resolve(), args)
    except (tomllib.TOMLDecodeError, UnicodeError, TypeError, AttributeError, SyntaxError) as e:
        print(f"Не удалось прочитать конфиг или метаданные релиза ({type(e).__name__}).")
        return 1
    except ValueError as e:
        print(e)
        return 1
    except (RunnerUnavailable, subprocess.TimeoutExpired) as e:
        print(f"Тесты релиза недоступны: {e}. Выкатки нет.")
        return 1
    except OSError as e:
        print(f"Не удалось подготовить выкатку ({type(e).__name__}).")
        return 1
    return wait_result(home, args.tag, deploy_id) if args.wait and deploy_id else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # python -I ignores PYTHONIOENCODING
    sys.exit(main())
