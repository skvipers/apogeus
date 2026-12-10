"""Post-hoc Windows active-log sharing audit, outside the frozen patch benchmark.

python research/harness/patches/audit_rotation.py OUTPUT.json
Writes the aggregate JSON and one JSON per candidate under OUTPUT/.
"""
import argparse
import collections
import ctypes
import json
import os
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path

HERE = Path(__file__).resolve().parent
PREFIX = "audit-fixture-"


@contextmanager
def deny_delete_and_write(path):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    handle = create(str(path), 0x80000000, 1, None, 3, 0x80, None)  # OPEN_EXISTING, FILE_SHARE_READ
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        if not kernel.CloseHandle(wintypes.HANDLE(handle)):
            raise ctypes.WinError(ctypes.get_last_error())


def snapshot(folder):
    """Include partially moved logs and differently named backup files."""
    locations = {}
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        raw = path.read_bytes()
        # Match the fixture payload, independent of JSON formatting or filename.
        markers = [i for i in range(6) for _ in range(raw.count(f"{PREFIX}{i:04d}!".encode()))]
        if markers:
            locations[path.relative_to(folder).as_posix()] = markers
    return {"by_file": locations, "by_content": sorted(n for ids in locations.values() for n in ids)}


def record(n):
    return {"seq": n, "payload": f"{PREFIX}{n:04d}!"}


def exercise():
    # This interpreter imports the candidate from its freshly extracted archive.
    sys.path.insert(0, str(Path.cwd()))
    from apogeus.gateway import Gateway
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        path = folder / "audit.jsonl"
        # Identical logical AND physical initial state for all candidates. Both mtime
        # and conventional archive numbering identify record zero as the oldest.
        for i, name in enumerate(["audit.3.jsonl", "audit.2.jsonl", "audit.1.jsonl", "audit.jsonl"]):
            entry = folder / name
            entry.write_bytes((json.dumps(record(i)) + "\n").encode())
            os.utime(entry, (1000000 + i,) * 2)
        gw = Gateway({}, {}, path, log_max_bytes=1)
        before = snapshot(folder)
        with deny_delete_and_write(path):
            try:
                gw._log(record(4))
                locked_error = None
            except Exception as exc:
                locked_error = type(exc).__name__
            locked = snapshot(folder)
        try:
            gw._log(record(5))
            recovery_error = None
        except Exception as exc:
            recovery_error = type(exc).__name__
        recovered = snapshot(folder)
        active = [row["seq"] for row in map(json.loads, path.read_text(encoding="utf-8").splitlines())]
        lost = collections.Counter(before["by_content"]) - collections.Counter(locked["by_content"])
        return dict(before=before, after_locked_append=locked, after_recovery=recovered,
                    lost_preexisting_while_locked=sorted(lost.elements()),
                    locked_exception=locked_error, recovery_exception=recovery_error,
                    recovery_active_records=active,
                    expected_retained_after_recovery=(recovered["by_content"] == [1, 2, 3, 5]))


def main(output):
    from bench import digest, git, unpack, child_env
    from case_rotation import CASE
    directory = HERE / "run-01" / "rotation"
    records = [json.loads(line) for path in sorted(directory.glob("*.jsonl"))
               for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    covered = {r["patch_file"] for r in records if r["patch_file"]}
    if covered != {p.name for p in directory.glob("*.patch")}:
        raise ValueError("Stored patches and journal disagree")
    trials = [{"variant": "historical_fixed", "revision": CASE["fixed"], "patch_file": None}]
    trials.extend({"variant": f"{r['cid']}-{r['arm']}-{r['attempt']}", "revision": CASE["base"],
                   "patch_file": r["patch_file"]} for r in records)
    archives = {rev: git("archive", rev).stdout for rev in (CASE["base"], CASE["fixed"])}
    for item in trials:
        if not item["patch_file"] and item["variant"] != "historical_fixed":
            item["status"] = "no_delivered_patch"
            continue
        with tempfile.TemporaryDirectory() as work:
            checkout = Path(work) / "checkout"
            unpack(archives[item["revision"]], checkout)
            if item["patch_file"]:
                patch = (directory / item["patch_file"]).read_bytes()
                item["patch_sha256"] = digest(patch)
                git("apply", "--whitespace=nowarn", "-", cwd=checkout, data=patch)
            env = child_env()
            env.pop("PYTHONPATH", None)
            env.pop("PYTHONHOME", None)
            child = subprocess.run([sys.executable, "-B", "-X", "utf8", str(Path(__file__).resolve()), "--child"],
                                   cwd=checkout, env=env, capture_output=True, check=True, timeout=25)
            item.update(status="measured", **json.loads(child.stdout))
    metadata = {"protocol": "post-hoc active-file sharing denial; dropped ID 4, append ID 5 after unlock",
                "platform": "Windows"}
    details = output.with_suffix("")
    if output.suffix.lower() != ".json" or output.exists() or details.exists():
        raise ValueError("Select an unused .json output and sibling directory")
    details.mkdir()
    for item in trials:
        with (details / f"{item['variant']}.json").open("x", encoding="utf-8") as f:
            json.dump({**metadata, **item}, f, ensure_ascii=False, indent=2)
            f.write("\n")
    with output.open("x", encoding="utf-8") as f:
        json.dump({**metadata, "measurements": trials}, f, ensure_ascii=False, indent=2)
        f.write("\n")


if __name__ == "__main__":
    if os.name != "nt":
        raise SystemExit("Windows physical share lock required")
    if sys.argv[1:] == ["--child"]:
        print(json.dumps(exercise()))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("output", type=Path)
        main(parser.parse_args().output)
