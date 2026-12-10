"""Reapply published patches to fresh historical files and rerun the gates without a model."""
import argparse
import concurrent.futures
import json
from pathlib import Path
import tempfile

from bench import HERE, TASKS, digest, git, grade, unpack


def replay(item):
    task, journal, row, archive = item
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp, "checkout")
        unpack(archive, path)
        patch = journal.parent / row["patch_file"]
        rc = git("apply", "--whitespace=nowarn", "-", cwd=path, data=patch.read_bytes(), check=False).returncode
        gates = {} if rc else grade(task, path)
        return {"case": row["case"], "cid": row["cid"], "arm": row["arm"], "attempt": row["attempt"],
                "patch_file": patch.name, "patch_sha256": digest(patch.read_bytes()),
                "applied": rc == 0, "matches_recorded_gates": rc == 0 and gates == row["gate"], "replayed": gates}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    freeze = json.loads((args.out / "freeze.json").read_bytes())
    if not all(digest((HERE / name).read_bytes()) == sha for name, sha in freeze["inputs"].items()):
        raise SystemExit("Frozen inputs have changed.")
    jobs = []
    for task in TASKS:
        archive = git("archive", task["base"]).stdout
        for path in sorted((args.out / task["id"]).glob("*.jsonl")):
            for line in path.read_text(encoding="utf-8").splitlines():
                row = json.loads(line)
                if row["patch_file"]:
                    jobs.append((task, path, row, archive))
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(replay, jobs))
    print(json.dumps(result, indent=2))
    if not result or any(not r["matches_recorded_gates"] for r in result):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
