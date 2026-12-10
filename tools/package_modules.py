"""Build the five downloadable beta modules from a release checkout."""

import argparse
from pathlib import Path
import tempfile
import tomllib
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_MODULES = ("cinema", "experiments", "leisure", "newspaper", "reminders")


def build_archives(output: Path) -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    license_text = (ROOT / "LICENSES" / "MIT.txt").read_bytes()
    output.mkdir(parents=True, exist_ok=True)
    for module_id in PUBLIC_MODULES:
        source = ROOT / "modules" / "installed" / module_id
        manifest_bytes = (source / "module.toml").read_bytes()
        manifest = tomllib.loads(manifest_bytes.decode("utf-8"))
        if (manifest["id"], manifest["tier"], manifest["status"], manifest["license"]) != (
            module_id, "installed", "active", "MIT"
        ):
            raise ValueError(f"{module_id}: unexpected release manifest")
        target = output / f"apogeus-module-{module_id}-{version}.zip"
        with tempfile.NamedTemporaryFile(dir=output, delete=False) as tmp:
            staging = Path(tmp.name)
        try:
            files = {"module.toml": manifest_bytes, "module.py": (source / "module.py").read_bytes(),
                     "LICENSE": license_text}
            with ZipFile(staging, "w") as archive:
                for name, data in files.items():
                    archive.writestr(ZipInfo(f"{module_id}/{name}"), data, compress_type=ZIP_DEFLATED)
            staging.replace(target)
        finally:
            staging.unlink(missing_ok=True)
        print(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="directory for the release ZIPs")
    build_archives(parser.parse_args().output)
