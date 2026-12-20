"""Build the arm64 Lambda zip without needing an arm64 machine (cross-installs manylinux wheels).

Usage: uv run python deploy/package.py [--output dist/stacpipe-lambda.zip]
Requires the `uv` executable on PATH and network access to PyPI.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

PLATFORM = "aarch64-manylinux_2_28"
PYTHON_VERSION = "3.12"
RUNTIME_DEPENDENCIES = ["boto3==1.45.5"]
UNZIPPED_LIMIT_MB = 250.0
REPO_ROOT = Path(__file__).resolve().parent.parent


def _run(command: list[str]) -> None:
    print("+", " ".join(command), file=sys.stderr)
    subprocess.run(command, check=True, cwd=REPO_ROOT)


def build_zip(output: Path) -> dict:
    uv = shutil.which("uv")
    if uv is None:
        raise SystemExit("uv is required on PATH to build the Lambda package")
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="stacpipe-lambda-") as work:
        work_path = Path(work)
        wheels = work_path / "wheels"
        site = work_path / "site"
        _run([uv, "build", "--wheel", "--out-dir", str(wheels), "."])
        wheel = next(wheels.glob("stacpipe-*.whl"))
        _run(
            [
                uv, "pip", "install",
                "--target", str(site),
                "--python-platform", PLATFORM,
                "--python-version", PYTHON_VERSION,
                "--only-binary", ":all:",
                str(wheel),
                *RUNTIME_DEPENDENCIES,
            ]
        )
        shutil.copy2(REPO_ROOT / "lambda" / "handler.py", site / "handler.py")

        files, unzipped = [], 0
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(site.rglob("*")):
                if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
                    continue
                arcname = path.relative_to(site).as_posix()
                archive.write(path, arcname)
                files.append(arcname)
                unzipped += path.stat().st_size

    unzipped_mb = unzipped / (1024 * 1024)
    result = {
        "zip": str(output),
        "zip_mb": round(output.stat().st_size / (1024 * 1024), 2),
        "unzipped_mb": round(unzipped_mb, 2),
        "files": len(files),
        "within_lambda_zip_limit": unzipped_mb < UNZIPPED_LIMIT_MB,
    }
    if unzipped_mb >= UNZIPPED_LIMIT_MB:
        result["note"] = (
            f"unzipped size is >= {UNZIPPED_LIMIT_MB:.0f} MB; Lambda zip deployment would fail, "
            "use the documented container-image fallback"
        )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default=str(REPO_ROOT / "dist" / "stacpipe-lambda.zip"))
    args = parser.parse_args(argv)
    result = build_zip(Path(args.output))
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["within_lambda_zip_limit"] else 1


if __name__ == "__main__":
    sys.exit(main())
