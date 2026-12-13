"""Build a versioned Windows x64 portable ZIP for GitHub Releases."""

import argparse
import hashlib
import os
import platform
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from . import __version__
from .prepare_unrar import prepare


def build(version):
    if sys.platform != "win32" or struct.calcsize("P") != 8 or platform.machine().lower() not in {"amd64", "x86_64"}:
        raise ValueError("Build the portable ZIP with 64-bit Python on Windows x64.")
    root = Path(__file__).resolve().parents[1]
    dist = root / "dist"
    dist.mkdir(exist_ok=True)
    asset = dist / f"FlowDropSmartExtract-v{version}-windows-x64.zip"
    if asset.exists():
        raise FileExistsError(f"A package already exists at {asset}.")
    prepare()

    temp_root = Path(tempfile.gettempdir()).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="flowdrop-windows-build-", dir=temp_root) as temporary:
        build_dir = Path(temporary).resolve(strict=True)
        if build_dir.parent != temp_root or not build_dir.name.startswith("flowdrop-windows-build-"):
            raise ValueError("Unexpected temporary build directory.")
        bundle = build_dir / "dist" / "FlowDropSmartExtract"
        subprocess.run([
            sys.executable, "-m", "PyInstaller", "--distpath", str(bundle.parent),
            "--workpath", str(build_dir / "work"), str(root / "smartextract" / "FlowDropSmartExtract.spec"),
        ], cwd=root, env={**os.environ, "SMARTEXTRACT_BUILD_VERSION": version}, check=True)
        executable = bundle / "FlowDropSmartExtract.exe"
        decoder = bundle / "_internal" / "smartextract" / "_unrar" / "UnRAR64.dll"
        if not executable.is_file() or not decoder.is_file():
            raise ValueError("PyInstaller did not produce the full Windows application.")

        with tempfile.NamedTemporaryFile(dir=dist, prefix=".smartextract-", suffix=".zip", delete=False) as temporary_zip:
            candidate = Path(temporary_zip.name)
        try:
            with zipfile.ZipFile(candidate, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as output:
                for file in sorted(bundle.rglob("*")):
                    if file.is_file():
                        if not file.resolve(strict=True).is_relative_to(bundle):
                            raise ValueError(f"Unexpected path in Windows bundle: {file}")
                        output.write(file, file.relative_to(bundle.parent))
                output.write(root / "docs" / "SMARTEXTRACT.md", "FlowDropSmartExtract/README-SmartExtract.md")
            with zipfile.ZipFile(candidate) as output:
                failing = output.testzip()
                if failing:
                    raise ValueError(f"Portable ZIP verification failed for {failing}.")
            candidate.rename(asset)
        finally:
            candidate.unlink(missing_ok=True)

    with asset.open("rb") as saved:
        digest = hashlib.file_digest(saved, "sha256").hexdigest()
    return asset.relative_to(root).as_posix(), digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-number", type=int, help="Patch version, set to the GitHub Actions run number in CI")
    args = parser.parse_args()
    major, minor, patch = map(int, __version__.split("."))
    patch = args.build_number if args.build_number is not None else patch
    if not 0 <= patch <= 65535:
        parser.error("The build number must be between 0 and 65535 for Windows file version metadata.")
    version = f"{major}.{minor}.{patch}"
    asset, digest = build(version)
    print(f"Built {asset}\nSHA-256 {digest}")
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as file:
            file.write(f"version={version}\nasset={asset}\nsha256={digest}\n")


if __name__ == "__main__":
    main()
