"""Measure disk use with generated, disposable archives of up to 128 MiB."""

import argparse
import json
import os
import shutil
import tempfile
import time
import zipfile
from pathlib import Path

from . import windows
from .archive import BLOCK
from .engine import new_job, run


def benchmark(parent, size_mib, entries, method, progressive):
    if not (1 <= entries <= 128 and 1 <= size_mib <= 128 and entries <= size_mib):
        raise ValueError("Use 1–128 MiB total and at most one entry per MiB.")
    parent = windows.local_path(parent).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="flowdrop-bench-", dir=parent) as created:
        root = Path(created).resolve(strict=True)
        if root.parent != parent or not root.name.startswith("flowdrop-bench-"):
            raise RuntimeError("Unexpected temporary benchmark directory.")
        source = root / "generated.zip"
        output = root / "out"
        output.mkdir()
        method_id = zipfile.ZIP_STORED if method == "stored" else zipfile.ZIP_DEFLATED
        with zipfile.ZipFile(source, "w", compression=method_id) as archive:
            for index in range(entries):
                blocks = size_mib // entries + (index < size_mib % entries)
                with archive.open(f"entry-{index:03}.bin", "w", force_zip64=True) as entry:
                    for _ in range(blocks):
                        entry.write(os.urandom(BLOCK))
        initial_archive = windows.allocated_file_size(source)
        initial_free = shutil.disk_usage(root).free
        peak = initial_archive
        lowest_free = initial_free

        def sample(_=None):
            nonlocal peak, lowest_free
            allocated = sum(windows.allocated_file_size(path) for path in root.rglob("*") if path.is_file())
            peak = max(peak, allocated)
            lowest_free = min(lowest_free, shutil.disk_usage(root).free)

        start = time.perf_counter()
        job, plan = new_job(source, output, progressive=progressive, confirmed=progressive, registry=root / "jobs")
        result = run(job, progress=sample, confirmed=progressive)
        sample()
        return {
            "mode": "progressive" if progressive else "safe",
            "entries": entries,
            "archive_logical_bytes": source.stat().st_size,
            "archive_allocated_before_bytes": initial_archive,
            "archive_allocated_after_bytes": windows.allocated_file_size(source),
            "estimated_peak_bytes_including_reserve": plan.peak,
            "sampled_peak_file_allocation_bytes": peak,
            "sampled_peak_additional_volume_bytes": initial_free - lowest_free,
            "actual_reclaimed_entry_bytes": result.reclaimed,
            "extracted_bytes": result.written,
            "elapsed_seconds": round(time.perf_counter() - start, 3),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", default=tempfile.gettempdir(), help="existing local NTFS test folder")
    parser.add_argument("--mib", type=int, default=16)
    parser.add_argument("--entries", type=int, default=4)
    parser.add_argument("--method", choices=("stored", "deflate"), default="stored")
    parser.add_argument("--progressive", action="store_true", help="reclaim only the benchmark's freshly generated ZIP")
    args = parser.parse_args()
    print(json.dumps(benchmark(args.workspace, args.mib, args.entries, args.method, args.progressive), indent=2))


if __name__ == "__main__":
    main()
