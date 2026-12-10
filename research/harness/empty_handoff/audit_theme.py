"""Post-hoc cross-check with the release's real channel integration test for theme sharing."""
import json
from pathlib import Path
import sys
import tempfile

from study import bench, CASES

SUITE = ("import unittest\nunittest.main(module=None, argv=['audit', '-v', "
         "'tests.test_appearance.ThemePreviewTest.test_presets_respect_existing_active_custom_theme'])")


def audit(out):
    task = next(item for item in CASES if item["id"] == "theme_exchange")
    archive = bench.git("archive", task["base"]).stdout
    test_file = "tests/test_appearance.py"
    checks = bench.git("show", task["fixed"] + ":" + test_file).stdout
    fixed_file = bench.git("show", task["fixed"] + ":" + task["target"]).stdout
    results = {}
    for candidate in ["base", "fixed", *sorted(out.glob("*-theme_exchange/*.patch"))]:
        with tempfile.TemporaryDirectory() as name:
            grader = Path(name, "project")
            bench.unpack(archive, grader)
            (grader / test_file).write_bytes(checks)
            key = candidate
            if candidate == "fixed":
                (grader / task["target"]).write_bytes(fixed_file)
            if isinstance(candidate, Path):
                bench.git("apply", "--whitespace=nowarn", "-", cwd=grader, data=candidate.read_bytes())
                key = candidate.relative_to(out).as_posix()
            results[key] = bench.checks(SUITE, grader)
    if results["base"]["ok"] or not results["fixed"]["ok"]:
        raise RuntimeError(f"Unqualified release audit: {results}")
    bench.write_json(out / "theme-release-audit.json", {"post_hoc": True, "suite": SUITE, "results": results})


if __name__ == "__main__":
    audit(Path(sys.argv[1]).resolve())
