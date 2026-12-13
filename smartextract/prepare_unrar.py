"""Prepare the checksum-pinned RARLAB x64 decoder without running its installer."""

import hashlib
import subprocess
import tempfile
from pathlib import Path
from urllib.request import Request, urlopen


VENDOR = Path(__file__).resolve().parent / "_unrar"
DLL_NAME = "UnRAR64.dll"
LICENSE_NAME = "license.txt"
INSTALLER_URL = "https://www.rarlab.com/rar/unrardll-723.exe"
INSTALLER_SHA256 = "68b064b34691988158c4126d3cf422f4e74a7d1d618c26bafc93b4e502b88b55"
RAR5_SIGNATURE = b"Rar!\x1a\x07\x01\x00"
MEMBERS = {
    "x64/UnRAR64.dll": (DLL_NAME, "894b7d2db8d6363eb12f30c7b89f48eab9e71963b8b438675bdd64c12dd59bcc"),
    "license.txt": (LICENSE_NAME, "2933572c0589934d80bc868cd37a15ae44791f2ba53927108791da6105b0bfad"),
}


def matches(path, digest):
    if not path.is_file():
        return False
    with path.open("rb") as content:
        return hashlib.file_digest(content, "sha256").hexdigest() == digest


def prepare():
    if all(matches(VENDOR / name, digest) for name, digest in MEMBERS.values()):
        return VENDOR
    request = Request(INSTALLER_URL, headers={"User-Agent": "FlowDrop-SmartExtract-Build"})
    with urlopen(request, timeout=30) as response:
        installer = response.read(2 * 1024 * 1024)
    if hashlib.sha256(installer).hexdigest() != INSTALLER_SHA256:
        raise ValueError("The RARLAB download did not match the pinned UnRAR installer checksum.")

    base = Path(tempfile.gettempdir()).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="smartextract-unrar-", dir=base) as created:
        temporary = Path(created).resolve(strict=True)
        if temporary.parent != base or not temporary.name.startswith("smartextract-unrar-"):
            raise ValueError("Unexpected UnRAR preparation directory.")
        archive = temporary / "decoder.rar"
        archive.write_bytes(installer[installer.index(RAR5_SIGNATURE):])
        extracted = {}
        for member, (name, digest) in MEMBERS.items():
            result = subprocess.run(["tar.exe", "-xOf", str(archive), member], capture_output=True, check=True)
            if hashlib.sha256(result.stdout).hexdigest() != digest:
                raise ValueError(f"UnRAR component checksum mismatch: {name}")
            extracted[name] = result.stdout
    VENDOR.mkdir(exist_ok=True)
    for name, content in extracted.items():
        (VENDOR / name).write_bytes(content)
    return VENDOR


if __name__ == "__main__":
    print(f"RARLAB UnRAR 7.23 verified in {prepare()}")
