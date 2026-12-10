"""Rehearse a tagged server upgrade against a disposable, populated Direct home."""
import argparse
import hashlib
import json
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from urllib.error import URLError
from urllib.request import Request, urlopen

import deploy


class Owner:
    def __init__(self, port, token):
        self.base = f"http://127.0.0.1:{port}/api/v1/"
        self.token = token

    def request(self, route, payload=None, method=None, content_type="application/json"):
        body = payload
        if payload is not None and not isinstance(payload, bytes):
            body = json.dumps(payload).encode()
        headers = {"Authorization": f"Bearer {self.token}", "Idempotency-Key": secrets.token_hex(12),
                   "Content-Type": content_type}
        with urlopen(Request(self.base + route, body, headers, method=method), timeout=12) as response:
            data = response.read()
            return json.loads(data) if response.headers.get_content_type() == "application/json" else data


def wait(check, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if result := check():
                return result
        except (URLError, ConnectionError, TimeoutError):
            pass
        time.sleep(.25)
    raise RuntimeError("Timed out waiting for " + check.__name__)


def populate(api):
    settings = api.request("settings")
    api.request("settings", {"revision": settings["revision"], "quiet_hours": "02:00-06:00"}, "PATCH")
    api.request("memory", {"layer": "world", "text": "Calibration tiles are green."})
    project = api.request("workspace/projects", {"name": "Upgrade specimen"})["project"]
    note = api.request("notes", {"title": "Calibration", "text": "Tile count: 8",
                                 "tags": "", "project_ids": [project["id"]]})
    content = b"%PDF-1.4\n% upgrade specimen\n%%EOF"
    boundary = "apogeus-" + secrets.token_hex(12)
    header = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="sample.pdf"\r\n'
              'Content-Type: application/pdf\r\n\r\n').encode()
    file = api.request("attachments", header + content + f"\r\n--{boundary}--\r\n".encode(),
                       content_type=f"multipart/form-data; boundary={boundary}")
    turn = api.request("messages", {"text": "Upgrade specimen hello"})

    def reply():
        rows = api.request("messages")["messages"]
        return next((m for m in rows if m["reply_to"] == turn["id"] and m["status"] == "complete"), None)
    answer = wait(reply)
    if "Upgrade specimen hello" not in answer["text"]:
        raise RuntimeError("Expected an echo-provider chat reply before upgrading")
    file_turn = api.request("messages", {"text": "Attached specimen", "attachment_ids": [file["id"]]})
    return project["id"], note["id"], [turn["id"], answer["id"], file_turn["id"]], file["id"], content


def observe(api, specimen):
    project, note_id, turn_ids, file_id, content = specimen
    settings = api.request("settings")
    memory = [r for r in settings["memory"]["world"] if r["text"] == "Calibration tiles are green."]
    linked = api.request(f"workspace/projects/{project}/resume")["linked_notes"]
    note = next(n for n in linked if str(n["id"]) == str(note_id))
    rows = {m["id"]: m for m in api.request("messages")["messages"]}
    turns = [{k: rows[mid][k] for k in ("id", "conversation_id", "role", "text", "reply_to", "attachments")}
             for mid in turn_ids]
    blob = api.request(f"attachments/{file_id}/content")
    if (settings["quiet_hours"] != "02:00-06:00" or not memory or note["text"] != "Tile count: 8"
            or project not in note["project_ids"] or blob != content
            or file_id not in [f["id"] for f in turns[-1]["attachments"]]):
        raise RuntimeError("Could not read back the populated upgrade specimen")
    session = api.request("session")
    return {"quiet_hours": settings["quiet_hours"], "memory": memory, "note": note, "turns": turns,
            "session": {k: session[k] for k in ("instance_id", "account_id", "device_id")},
            "attachment_sha256": hashlib.sha256(blob).hexdigest()}


def rehearse(repo, previous, candidate):
    old_sha, new_sha = (deploy.revision(repo, tag) for tag in (previous, candidate))
    if old_sha == new_sha:
        raise ValueError("Select distinct previous and candidate revisions")
    with tempfile.TemporaryDirectory(prefix="apogeus-upgrade-") as tmp:
        home = Path(tmp) / "home"
        rel = home / "releases" / previous
        deploy.extract(old_sha, rel, repo=repo)
        subprocess.run([sys.executable, rel / "tools/install.py", "--home", home, "--local-channel"],
                       check=True, stdout=subprocess.DEVNULL)
        config = '[provider]\nkind = "echo"\n[telegram]\nenabled = false\n[loop]\ntick_s = 1\n'
        (home / "config/apogeus.toml").write_text(config, encoding="utf-8")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        config_path = home / "config/owner-channel.json"
        channel = json.loads(config_path.read_text(encoding="utf-8"))
        config_path.write_text(json.dumps({**channel, "port": port}), encoding="utf-8")
        owner = Owner(port, next((home / "secrets").glob("owner-*.token")).read_text().strip())
        (rel / deploy.STAMP).write_text(old_sha, encoding="ascii")
        plan = deploy.launch_plan(rel, old_sha, home, tomllib.loads(config), "echo")
        deploy.write_state(home, {"current": previous, "launch": plan})
        with subprocess.Popen([sys.executable, home / "supervisor.py", "--home", home]) as supervisor:
            try:
                wait(lambda: owner.request("session"))
                specimen = populate(owner)
                before = observe(owner, specimen)
                print(f"Seeded and read previous {previous} ({old_sha}).", flush=True)
                subprocess.run([sys.executable, Path(deploy.__file__), "--home", home, "--repo", repo,
                                "--tag", candidate, "--commit", new_sha, "--wait"], check=True, timeout=1500)
                state = deploy.read_state(home)
                if state["current"] != candidate or state["result"]["outcome"] != "deployed":
                    raise RuntimeError("Supervisor did not promote the candidate")
                after = observe(owner, specimen)
                if after != before:
                    raise RuntimeError("Changed after upgrade: " + ", ".join(k for k in before if before[k] != after[k]))
                print(f"Verified settings, memory, linked note, chat, attachment and pairing on {candidate} ({new_sha}).")
            finally:
                (home / "STOP").touch()
                supervisor.wait(timeout=45)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=deploy.REPO)
    parser.add_argument("--previous", required=True)
    parser.add_argument("--candidate", required=True)
    args = parser.parse_args()
    rehearse(args.repo.resolve(), args.previous, args.candidate)
