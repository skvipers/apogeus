"""Exploratory one-turn Luna repeat with the absolute allowed checkout in the request."""
import argparse
import json
from pathlib import Path
import shutil
import tempfile
from unittest.mock import patch

import bench
import inference
import probe_delivery


ROOT_HINT = "The absolute root of the supplied Windows working copy is {root}. Use this exact directory as the working directory for project reads and edits. The requested source file and the skill path are relative to that root."


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    freeze = json.loads(probe_delivery.FREEZE.read_bytes())
    if not all(bench.digest((bench.HERE / n).read_bytes()) == sha for n, sha in freeze["inputs"].items()):
        raise SystemExit("Frozen inputs have changed.")
    args.out.mkdir(parents=True, exist_ok=False)
    archive = bench.git("archive", probe_delivery.CASE["base"]).stdout
    real = inference.run_model
    evidence = {}

    def rooted(cid, work, prompt, home, timeout, *, skill_id):
        grounded = prompt + "\n\n" + ROOT_HINT.format(root=work.resolve())
        evidence["effective_prompt_sha256"] = bench.digest(grounded.encode())
        return real(cid, work, grounded, home, timeout, skill_id=skill_id)

    with tempfile.TemporaryDirectory() as tmp, patch.object(inference, "run_model", rooted):
        row = probe_delivery.one_turn("path", archive, Path(tmp))
        for candidate in Path(tmp).glob("*.patch"):
            shutil.copyfile(candidate, args.out / candidate.name)
    row.update(evidence, arm="path_with_working_directory", appended_hint=ROOT_HINT,
               probe_sha256=bench.digest(Path(__file__).read_bytes()))
    bench.write_json(args.out / "result.json", row)
    print(row["status"], row["diagnostic"]["outcome"], "passed=", row["passed"])


if __name__ == "__main__":
    main()
