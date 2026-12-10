"""Сторож prod (ARCHITECTURE §8). Отдельный файл без импортов из apogeus: плохая выкатка не должна
сломать того, кто её откатывает. Ставится в дом экземпляра (tools/install.py) и меняется только вручную.

Запуск: pythonw supervisor.py --home <дом>   (Планировщик Windows, «при входе в систему»)

Дом:
  deploy.json        current — проверенный релиз, pending — кандидат или проверка отката
  releases/<tag>/    код релизов
  data/health.json   пишет сервис: ts — процесс жив, loop_ts — цикл не завис
  STOP               существует — остановить сервис и выйти

Что делает:
- держит запущенным релиз current;
- current сменился (выкатка) — перезапускает на новый релиз и ждёт PROBATION_S;
  упал или не здоров за это время — откат на previous и сообщение владельцу в Telegram;
- вне выкатки: упал — перезапуск с паузой; завис — убить и перезапустить; серия падений — сообщение.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

CHECK_S = 5
PROBATION_S = 30
READY_TIMEOUT_S = 240
HEALTH_PROTOCOL = 2
UNREADABLE_LIMIT = 3   # Consecutive failed reads of health.json before declaring unhealthy
BEAT_STALE_S = 60      # Background process heartbeat
LOOP_STALE_S = 600     # Main loop heartbeat (a model call can take up to 3 minutes)
CRASH_WINDOW_S = 600
CRASH_ALERT = 3


def console_python(exe: str) -> str:
    """Сервис — под консольным python.exe c CREATE_NO_WINDOW: у него консоль без окна, и её наследуют все дети.
    Под pythonw.exe (GUI, консоли нет) каждый git/python, запущенный сервисом или тестами, открывал своё окно —
    мелькание во время /ab check (05.11). На GUI-процесс флаг CREATE_NO_WINDOW не действует."""
    p = Path(exe)
    if p.name.lower() == "pythonw.exe" and p.with_name("python.exe").exists():
        return str(p.with_name("python.exe"))
    return exe


class Supervisor:
    def __init__(self, home: Path, python: str = sys.executable):
        self.home = home
        self.python = python
        self.child: subprocess.Popen | None = None
        self.started_at = 0.0
        self.unreadable = 0  # Consecutive failed reads of health.json
        self.running_tag: str | None = None
        self.running_launch: dict | None = None
        self.launch_id = ""
        self.trial_id: tuple[str, bool] | None = None
        self.ready_since: float | None = None
        self.first_legacy_loop: float | None = None
        self.crashes: list[float] = []
        self.alerted = False
        self.log_path = home / "data" / "logs" / "supervisor.log"
        self.capability_file = home / ".supervisor.ready.json"
        self.source_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

    # --- utilities ---
    def log(self, msg: str):
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")

    def read_state(self) -> dict:
        p = self.home / "deploy.json"
        try:
            state = json.loads(p.read_text(encoding="utf-8"))
            return state if isinstance(state, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def write_state(self, st: dict):
        p = self.home / "deploy.json"
        tmp = p.with_suffix(".supervisor.tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        for attempt in range(5):
            try:
                tmp.replace(p)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)

    def health(self) -> dict:
        try:
            health = json.loads((self.home / "data" / "health.json").read_text(encoding="utf-8"))
            return health if isinstance(health, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def announce_protocol(self):
        marker = self.capability_file.with_suffix(".tmp")
        marker.write_text(json.dumps({"protocol": HEALTH_PROTOCOL, "sha256": self.source_hash,
                                      "ts": time.time()}), encoding="utf-8")
        marker.replace(self.capability_file)

    def telegram(self, text: str):
        """Прямое сообщение владельцу, мимо ассистента. Токен не логируется."""
        token, chat = "", 0
        for f in sorted((self.home / "secrets").glob("*.env")):
            for line in f.read_text(encoding="utf-8-sig").splitlines():
                if line.strip().startswith("TELEGRAM_TOKEN="):
                    token = line.split("=", 1)[1].strip().strip('"')
        cfg = self.home / "config" / "apogeus.toml"
        if cfg.exists():
            m = re.search(r"owner_chat_id\s*=\s*(-?\d+)", cfg.read_text(encoding="utf-8"))
            chat = int(m.group(1)) if m else 0
        if not token or not chat:
            self.log("telegram: нет токена или chat_id — сообщение только в лог")
            return
        data = urllib.parse.urlencode({"chat_id": chat, "text": "[сторож] " + text}).encode()
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20).read()
        except Exception as e:  # noqa: BLE001 — log exception type only: message text may contain a URL with a token
            self.log(f"telegram: не отправлено ({type(e).__name__})")

    # --- process ---
    def start(self, tag: str, launch: dict | None = None, *, trial: bool = False):
        self.running_tag, self.running_launch = tag, launch
        self.launch_id = uuid.uuid4().hex
        self.unreadable = 0
        self.ready_since = self.first_legacy_loop = None
        rel = self.home / "releases" / tag
        if not (rel / "apogeus").is_dir():
            self.log(f"нет релиза {rel}")
            return
        launch = launch or {}
        sha = launch.get("sha", "")
        args = [console_python(self.python), "-m", "apogeus", "--home", str(self.home)]
        if launch.get("provider"):
            args.extend(["--provider", launch["provider"]])
        env = {**os.environ, "APOGEUS_LAUNCH_ID": self.launch_id, "APOGEUS_RELEASE_SHA": sha}
        env["APOGEUS_DEPLOY_TRIAL"] = self.launch_id if trial and launch.get("protocol") == HEALTH_PROTOCOL else ""
        self.started_at = time.time()
        try:
            if sha and (rel / ".commit").read_text(encoding="utf-8").strip() != sha:
                self.log(f"отпечаток релиза {tag} отличается от ожидаемого")
                return
            with (self.home / "data" / "logs" / "service.log").open("ab") as out:
                self.child = subprocess.Popen(args + ["run"], cwd=rel, env=env,
                    stdout=out, stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as e:
            self.log(f"не удалось запустить {tag}: {type(e).__name__}")
            return
        self.log(f"запущен {tag}, pid {self.child.pid}")

    def stop(self):
        if self.child and self.child.poll() is None:
            if os.name == "nt":
                # A venv launcher can own a separate python.exe that also polls Telegram.
                taskkill = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32" / "taskkill.exe"
                try:
                    subprocess.run([str(taskkill), "/PID", str(self.child.pid), "/T", "/F"],
                                   capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    self.log(f"не удалось завершить дерево процесса: {type(exc).__name__}")
            if self.child.poll() is None:
                self.child.terminate()
            try:
                self.child.wait(15)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait(15)
            self.log(f"остановлен {self.running_tag}")
        self.child = None

    def alive(self) -> bool:
        return self.child is not None and self.child.poll() is None

    def healthy(self) -> tuple[bool, str]:
        if not self.alive():
            return False, "процесс не работает"
        h = self.health()
        now = time.time()
        # Unreadable health.json while the service is replacing it does not mean 'no heartbeat':
        # a single transient miss restarted a healthy v0.8.6 instance. Wait for consecutive misses.
        if not h:
            self.unreadable += 1
            if self.unreadable < UNREADABLE_LIMIT:
                return True, "health.json не прочитан, жду следующей проверки"
            return False, f"health.json не читается {self.unreadable} раз подряд"
        self.unreadable = 0
        problem = self.heartbeat_problem(h, now)
        return (False, problem) if problem else (True, h.get("state", "?"))

    def heartbeat_problem(self, health: dict, now: float) -> str | None:
        ts, loop = health.get("ts"), health.get("loop_ts")
        if not all(type(v) is int or (type(v) is float and math.isfinite(v)) for v in (ts, loop)):
            return "неверный формат пульса"
        if ts < self.started_at or loop < self.started_at or ts > now + CHECK_S or loop > ts:
            return "нет пульса от процесса"
        if now - ts > BEAT_STALE_S:
            return "пульс устарел"
        if now - loop > LOOP_STALE_S:
            return "основной цикл завис"
        launch = self.running_launch or {}
        if launch.get("protocol") == HEALTH_PROTOCOL and (
            health.get("protocol") != HEALTH_PROTOCOL or health.get("launch_id") != self.launch_id
            or health.get("release_sha") != launch["sha"]
        ):
            return "пульс другого запуска"
        if launch.get("version") and health.get("version") != launch["version"]:
            return "пульс другой версии"
        return None

    def ready(self, now: float) -> tuple[bool, str]:
        health = self.health()
        why = self.heartbeat_problem(health, now)
        if why or health.get("state") != "ok":
            self.ready_since = self.first_legacy_loop = None
            return False, why or "сервис ещё не готов"
        launch = self.running_launch or {}
        if launch.get("protocol") == HEALTH_PROTOCOL:
            if health.get("provider_ready") is not True:
                self.ready_since = None
                return False, "проверка провайдера не пройдена"
            if launch.get("telegram_required"):
                polled_at = health.get("telegram_poll_ok_at")
                fresh_since = max(self.started_at, now - launch.get("telegram_poll_limit", 40))
                if type(polled_at) not in (int, float) or not fresh_since <= polled_at <= health["ts"]:
                    self.ready_since = None
                    return False, "жду успешного опроса Telegram"
        else:
            # Older releases wrote ok before the loop ran. Require advancement to the next tick.
            if self.first_legacy_loop is None:
                self.first_legacy_loop = health["loop_ts"]
            if health["loop_ts"] <= self.first_legacy_loop:
                return False, "жду завершения цикла прежней версии"
        if self.ready_since is None:
            self.ready_since = now
        return now - self.ready_since >= PROBATION_S, "жду устойчивой готовности сервиса"

    # --- decisions ---
    def begin_rollback(self, st: dict, pending: dict, reason: str):
        self.stop()
        if st.get("current"):
            st["launch"] = pending["fallback"]
            pending.update(phase="rollback", since=time.time(), reason=reason)
            self.write_state(st)
            self.log(f"проверяю откат {pending['tag']} → {st['current']}: {reason}")
        else:
            self.finish(st, pending, "failed", f"Выкатка {pending['tag']} не прошла ({reason}). Прежней версии нет.")

    def finish(self, st: dict, pending: dict, outcome: str, message: str):
        st.update(pending=None, result={"id": pending["id"], "tag": pending["tag"], "outcome": outcome,
                                       "current": st.get("current")})
        if outcome == "deployed":
            st.pop("failed", None)
        else:
            st["failed"] = pending["tag"]
        self.write_state(st)
        self.log(message)
        self.telegram(message)

    def run_trial(self, st: dict, pending: dict):
        restoring = pending.get("phase") == "rollback"
        tag = st.get("current") if restoring else pending["tag"]
        launch = st.get("launch") if restoring else pending["launch"]
        attempt = (pending["id"], restoring)
        now = time.time()
        if now - pending["since"] >= READY_TIMEOUT_S:
            why = self.ready(now)[1] if attempt == self.trial_id and self.alive() else "сервис не запущен"
        elif attempt != self.trial_id:
            self.stop()
            self.trial_id = attempt
            self.start(tag, launch, trial=True)
            return
        elif not self.alive():
            why = "процесс упал при старте"
        elif self.ready(now)[0]:
            if restoring:
                self.finish(st, pending, "rolled_back", f"Выкатка {pending['tag']} не прошла. Работает {tag}.")
            else:
                st.update(previous=st.get("current"), previous_launch=pending.get("fallback"),
                          current=tag, launch=launch)
                self.finish(st, pending, "deployed", f"Выкатка {tag} прошла, работаю.")
            return
        else:
            return
        if restoring:
            self.finish(st, pending, "rollback_failed", f"Сбой отката {pending['tag']} на {tag}: {why}.")
        else:
            self.begin_rollback(st, pending, why)

    def step(self):
        st = self.read_state()
        pending = st.get("pending")
        if pending:
            if "id" in pending:
                self.run_trial(st, pending)
            else:
                self.log("обнаружена незавершённая выкатка прежним сторожем")
            return
        cur = st.get("current")
        launch = st.get("launch")
        if not cur:
            return
        if (cur, launch) != (self.running_tag, self.running_launch):
            self.stop()
            self.crashes.clear()
            self.alerted = False
            self.start(cur, launch)
            return
        now = time.time()

        if not self.alive():
            self.crashes = [t for t in self.crashes if now - t < CRASH_WINDOW_S] + [now]
            if len(self.crashes) >= CRASH_ALERT and not self.alerted:
                self.alerted = True
                self.telegram(f"{cur} падает: {len(self.crashes)} раз за 10 минут. См. data/logs/service.log")
            pause = min(5 * 2 ** (len(self.crashes) - 1), 300)
            self.log(f"{cur} не работает, перезапуск через {pause} с")
            time.sleep(pause)
            self.start(cur, launch)
            return
        if now - self.started_at > BEAT_STALE_S + 30:
            ok, why = self.healthy()
            if not ok:
                self.log(f"{cur}: {why} — перезапуск")
                self.telegram(f"Перезапускаю {cur}: {why}.")
                self.stop()
                self.start(cur, launch)

    @contextlib.contextmanager
    def instance_lock(self):
        """Один сторож на дом: повторный запуск задачи не поднимает второй экземпляр сервиса."""
        self.home.mkdir(parents=True, exist_ok=True)
        with (self.home / ".supervisor.lock").open("a+b") as stream:
            stream.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield False
                return
            yield True

    def loop(self):
        with self.instance_lock() as acquired:
            if not acquired:
                self.log(f"другой сторож уже работает для дома {self.home} — выхожу")
                return
            self.log(f"сторож запущен, дом {self.home}")
            try:
                while not (self.home / "STOP").exists():
                    try:
                        self.announce_protocol()
                    except OSError as e:
                        self.log(f"не удалось обновить маркер сторожа: {type(e).__name__}")
                    try:
                        self.step()
                    except Exception as e:  # noqa: BLE001 — supervisor must never crash
                        self.log(f"ошибка сторожа: {type(e).__name__}: {e}")
                    time.sleep(CHECK_S)
            finally:
                try:
                    self.capability_file.unlink(missing_ok=True)
                finally:
                    self.stop()
                    self.log("сторож остановлен (STOP)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", required=True)
    args = ap.parse_args()
    Supervisor(Path(args.home).resolve()).loop()


if __name__ == "__main__":
    main()
