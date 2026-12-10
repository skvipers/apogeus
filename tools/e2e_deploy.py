"""Exercise a supervised deployment with real processes and four full test runs.

python tools/e2e_deploy.py --workdir <empty-temporary-directory>

Create a temporary repository from the public working tree and deploy tagged
releases to a fresh instance home. Check that the supervisor accepts a healthy
release, rolls back crashed and unready candidates, restarts a terminated
service, rejects a release with a failing test, and shuts down on STOP.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def run(args, cwd, check=True):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", env=env)
    if check and r.returncode != 0:
        raise SystemExit(f"{args}: {r.returncode}\n{r.stdout}\n{r.stderr}")
    return r


def wait_for(pred, timeout, what):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return
        time.sleep(0.5)
    raise SystemExit(f"FAIL: не дождался — {what}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", required=True)
    w = Path(ap.parse_args().workdir).resolve()
    w.mkdir(parents=True, exist_ok=True)
    if any(w.iterdir()):
        raise SystemExit("workdir должна быть пустой")
    repo, home = w / "repo", w / "home"
    run(["git", "init", "-q", str(repo)], w)
    git = ["git", "-c", "user.name=e2e", "-c", "user.email=e2e@local"]
    # Start with the export itself so ignored private sources and deleted files stay out.
    paths = run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], REPO).stdout
    for rel in paths.split("\0"):
        src = REPO / rel
        if rel and src.is_file():
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_bytes(src.read_bytes())
    # The source index can explicitly track files matched by an ignore rule.
    run(git + ["add", "--force", "-A"], repo)
    run(git + ["commit", "-qm", "e2e base", "--allow-empty"], repo)
    run(git + ["tag", "e2e-good"], repo)
    # Broken release: tests pass, but the service crashes on startup
    app = repo / "apogeus" / "app.py"
    app_source = app.read_text(encoding="utf-8")
    trial_start = '        if self._deployment_trial:\n            self.write_health("starting", loop=True)'
    assert app_source.count(trial_start) == 1
    app.write_text(app_source.replace(trial_start,
        '        if self._deployment_trial and os.environ.get("APOGEUS_LAUNCH_ID"):\n'
        '            raise RuntimeError("e2e: сломано")\n' + trial_start, 1), encoding="utf-8")
    run(git + ["commit", "-qam", "broken"], repo)
    run(git + ["tag", "e2e-bad"], repo)
    poll = '                try:\n                    if channel and poll_exec is not None:'
    assert app_source.count(poll) == 1
    app.write_text(app_source.replace(poll,
        '                try:\n'
        '                    if self._deployment_trial and os.environ.get("APOGEUS_LAUNCH_ID"):\n'
        '                        raise GatewayError("e2e: сеть")\n'
        '                    if channel and poll_exec is not None:', 1), encoding="utf-8")
    run(git + ["commit", "-qam", "degraded"], repo)
    run(git + ["tag", "e2e-degraded"], repo)

    run([sys.executable, "tools/install.py", "--home", str(home)], repo)
    (home / "config" / "apogeus.toml").write_text(
        '[provider]\nkind = "echo"\n[telegram]\nenabled = false\n[loop]\ntick_s = 1\n', encoding="utf-8")

    spec = importlib.util.spec_from_file_location("sup", home / "supervisor.py")
    sup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sup)
    sup.CHECK_S, sup.PROBATION_S, sup.BEAT_STALE_S, sup.READY_TIMEOUT_S = 1, 3, 40, 12
    s = sup.Supervisor(home)
    t = threading.Thread(target=s.loop, daemon=True)
    t.start()
    try:
        wait_for(s.capability_file.exists, 5, "маркер нового протокола сторожа")
        exercise_release(repo, home, git, s)
    finally:
        (home / "STOP").touch()
        t.join(20)
    assert not t.is_alive() and not s.alive()
    print("OK 5: STOP останавливает сторожа и сервис")
    print("\n".join((home / "data" / "logs" / "supervisor.log").read_text(encoding="utf-8").splitlines()[-12:]))


def exercise_release(repo, home, git, s):
    state = lambda: json.loads((home / "deploy.json").read_text(encoding="utf-8"))

    # 1. Healthy deploy
    r = run([sys.executable, "tools/deploy.py", "--home", str(home), "--tag", "e2e-good", "--wait"], repo, check=False)
    assert r.returncode == 0, f"good deploy: {r.stdout}{r.stderr}"
    assert state()["current"] == "e2e-good" and not state()["pending"]
    print("OK 1: хорошая версия выкатилась")

    # 2. Broken deploy -> rollback
    r = run([sys.executable, "tools/deploy.py", "--home", str(home), "--tag", "e2e-bad", "--wait"], repo, check=False)
    assert r.returncode == 1, f"bad deploy should fail: {r.stdout}{r.stderr}"
    assert state()["current"] == "e2e-good" and state()["result"]["outcome"] == "rolled_back"
    assert state()["result"]["tag"] == "e2e-bad"
    wait_for(lambda: s.running_tag == "e2e-good" and s.alive(), 20, "хорошая версия снова запущена")
    print("OK 2: сломанная версия откатилась")

    r = run([sys.executable, "tools/deploy.py", "--home", str(home), "--tag", "e2e-degraded", "--wait"], repo, check=False)
    assert r.returncode == 1 and state()["current"] == "e2e-good", f"degraded: {r.stdout}{r.stderr}"
    assert state()["result"]["outcome"] == "rolled_back" and state()["result"]["tag"] == "e2e-degraded"
    print("OK: живой, но неготовый кандидат откатился")

    # 3. Process killed -> restart
    pid = s.child.pid
    s.child.kill()
    wait_for(lambda: s.alive() and s.child.pid != pid, 30, "перезапуск после падения")
    print("OK 3: упавший процесс перезапущен")

    # 4. Failing tests -> release rejected
    tests = repo / "tests" / "test_core.py"
    tests.write_text(tests.read_text(encoding="utf-8") + "\n\nclass Broken(unittest.TestCase):\n"
                     "    def test_fail(self):\n        self.fail('e2e')\n", encoding="utf-8")
    run(git + ["commit", "-qam", "broken tests"], repo)
    run(git + ["tag", "e2e-redtests"], repo)
    r = run([sys.executable, "tools/deploy.py", "--home", str(home), "--tag", "e2e-redtests"], repo, check=False)
    assert r.returncode == 1 and state()["current"] == "e2e-good", r.stdout
    print("OK 4: релиз с красными тестами не выкатывается")

if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
