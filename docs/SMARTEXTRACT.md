# FlowDrop SmartExtract

SmartExtract is a separate, offline Windows app for local ZIP, ZIP64 and single-volume RAR archives. The archive and extracted bytes stay on your local drive. The FlowDrop website has a `/smartextract` information page with links for the Windows app.

## Use the desktop app

1. Start `FlowDropSmartExtract.exe` from its extracted application folder, or run `python -m smartextract` from the project root after installing the desktop dependencies.
2. Drop a ZIP or RAR archive onto the window and choose an existing output folder on an NTFS volume.
3. Select **Inspect archive**. Review the entry order, available space, conventional peak, estimated peak and reclaimable allocation. For ZIP files, select **Progressive extraction** and inspect again to see the alternative plan.
4. Start with **Safe extraction** by leaving the progressive checkbox clear. To consume the archive, enable progressive mode and confirm the source path in the destructive confirmation dialog. Progressive extraction requires the archive and output on the **same local NTFS volume**.
5. Pause or cancel if needed. The **Recovery** tab lists jobs and lets you resume an interrupted extraction. Keep your extracted files, staging directory, source and journal together until the job finishes.
6. Use **Delete consumed ZIP** from Recovery only after a progressive job completes. This checks the saved files and asks for a separate confirmation before removing the source.

Progressive extraction permanently zeroes the covered compressed ranges. An interrupted source ZIP is for SmartExtract recovery and can fail verification in ordinary ZIP readers. The logical ZIP size remains unchanged while physical disk allocation can fall. [Microsoft sparse file operations](https://learn.microsoft.com/en-us/windows/win32/fileio/sparse-file-operations)

RAR extraction uses safe mode and preserves the source archive. It supports single-volume RAR 3/4 and RAR5 archives, including solid compression. Solid entries are decoded in archive order. Recovery may replay earlier entries to rebuild the decoder dictionary. Space requirements include the full extracted output. Password-protected archives, volumes, link records and dictionaries above 512 MiB are unsupported.

## How space is calculated

Each entry must fit as a complete temporary output before its compressed blocks can be released. The temporary file is renamed on the same volume to its final name. The planner rounds output costs to NTFS cluster size, counts only allocated and aligned source spans it can attempt to reclaim, and reserves 16 MiB plus journal overhead. It orders available entries to reduce the estimated peak and checks actual free space again before each write. Reported peak estimates include the reserved space and apply to the archive and output files, with current free space accounting for other files on the volume.

For a 200 GB archive with 200 GB of outputs and 100 GB free, four independently stored 50 GB files can fit in the model. A single 200 GB entry cannot fit within the available space because the full output has to exist before its source range is punched. Compression ratios and disk layout affect the result, so inspect the specific archive. Tested Windows behavior reports actual allocated-range changes after each reclaim. [Microsoft allocated range queries](https://learn.microsoft.com/en-us/windows/win32/api/winioctl/ni-winioctl-fsctl_query_allocated_ranges)

## Disk operations and recovery

The inspector uses Python’s ZIP directory parser and checks the physical ZIP and ZIP64 end records, local headers, local size fields, data descriptors and non-overlapping ranges independently. It fingerprints the directory and local metadata so the desktop app can detect changes after a dry-run. It accepts independent, single-volume stored and DEFLATE entries. Multi-disk ZIPs, self-extracting prefixes, unsupported layout extensions, encrypted entries and unsupported compression methods are rejected. Directories and zero-length files are supported. Inspection allows up to 100,000 entries, 64 MiB of central directory data and 128 components per path.

Each job uses a SQLite journal under `%LOCALAPPDATA%\FlowDrop\SmartExtract\jobs`. The journal binds the source NTFS file identity, logical length and metadata fingerprint to the ordered entries and output folder. The destination’s `.flowdrop-work-*` folder holds partial files. The implementation uses bounded 1 MiB buffers and verifies the exact decompressed size and CRC32. It flushes each staged file and records its identity and SHA-256 digest before renaming it without replacement.

After the rename, the engine locks the final file, reads it back against the journal digest and flushes it. It commits reclamation intent and the before-allocation count with SQLite `synchronous=FULL`. Only then does it call `FSCTL_SET_ZERO_DATA` on an aligned span inside that entry’s compressed payload and flush the source. Headers, name records, descriptors and directory records stay available. The journal records actual remaining allocation before marking the entry done. [Microsoft zero-data operation](https://learn.microsoft.com/en-us/windows/win32/api/winioctl/ni-winioctl-fsctl_set_zero_data)

Recovery checks already completed outputs and their associated allocation records. A prepared file can be resumed before or after the rename. An interrupted punch can be reconciled by checking the verified output and querying the actual range before any additional reclaim. A partially written entry restarts from byte zero using its intact compressed input. A changed or missing verified output stops recovery. Recovery assumes that Windows and the disk honor flushes and that the verified output is retained once source bytes have been consumed.

## Security and privacy

- Safe mode is the default. Selecting progressive mode and deleting the finished archive each require explicit confirmation.
- Output path validation rejects traversals, absolute paths, alternate data streams, device names, duplicate aliases, symlink entries and reparse points. Existing output files are protected from replacement. Select local folders you control for the source, output and journal.
- Win32 sharing modes hold the source against concurrent writes and deletion. Independent jobs use an exclusive journal lock. The engine verifies temporary file identities before reopening them and uses non-replacing final renames. File checks and the storage budget limit output to the sizes declared in the reviewed plan.
- All archive processing uses local disk I/O. Extracted files stay inert. Nested archives are ordinary output files and automatic nested extraction is disabled.
- The destructive workflow is validated on generated fixtures. Keep independent copies of important files while assessing the utility on your hardware.

## Build a Windows executable

Use a supported 64-bit Windows Python installation. From the repository root in PowerShell run the following.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r smartextract/requirements.txt
.\.venv\Scripts\python.exe -m smartextract.build_windows
```

The build creates `dist/FlowDropSmartExtract-v<version>-windows-x64.zip`. Extract the whole ZIP, launch `FlowDropSmartExtract.exe` and keep `_internal` beside it. The package bundles the pinned RARLAB UnRAR x64 decoder and its license, and keeps the Qt DLLs and PySide6 and Shiboken license metadata accessible. The build uses checksum verification and extracts the needed files from the RARLAB package without running the installer. Windows may show a publisher warning for an unsigned build. [RARLAB developer downloads](https://www.rarlab.com/rar_add.htm) · [PySide6 licensing](https://doc.qt.io/qtforpython-6/) · [Windows SmartScreen](https://learn.microsoft.com/windows/apps/package-and-deploy/smartscreen-reputation)

The FlowDrop download button points to this repository’s [latest release](https://github.com/Skyadav1009/ProgressiveExtractor/releases/latest). The Windows build workflow publishes a new version when desktop code or build inputs change on `main`. Archive contents stay on the user’s PC. [GitHub Releases](https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases)

## Command-line checks and benchmarks

Use an existing output directory for both commands below. The second command grants permission to consume source ranges.

```powershell
python -m smartextract inspect C:\Temp\example.zip C:\Temp\extracted --progressive
python -m smartextract extract C:\Temp\example.zip C:\Temp\extracted --progressive --confirm-progressive
```

`python -m smartextract jobs` lists journals. `resume` takes the exact journal path and requires `--confirm-progressive` for a progressive job. `delete-archive` takes a completed job journal and requires `--confirm-delete`.

```powershell
python -m smartextract.prepare_unrar
python -m unittest discover -s smartextract/tests -v
python -m smartextract.benchmark --mib 16 --entries 4
python -m smartextract.benchmark --mib 16 --entries 4 --progressive
```

The benchmark generates fresh archives under the Windows temp folder and caps generated output at 128 MiB. It records archive allocation before and after, sampled peak file allocation and the minimum observed free space on the volume. Volume-wide measurements can include activity by other programs. ZIP64 tests force ZIP64 records on small generated fixtures. Physical validation uses generated test files, and the 200 GB case is covered by storage-planning arithmetic.

On a local NTFS benchmark with four stored entries totaling 16 MiB, the sampled peak file allocation was about 32.02 MiB in safe mode and 20.27 MiB in progressive mode. NTFS range queries reported 15.75 MiB reclaimed in progressive mode. These measurements apply to the generated archives.

## Interview notes

- **Why NTFS sparse files?** Punching holes can return physical allocation while preserving offsets used by the central directory. Short or unaligned spans may leave allocation behind.
- **Why verify before punching?** Reclamation destroys source bytes. The flushed output and a committed journal record must exist first so recovery can safely reconcile either side of an interrupted reclaim.
- **Why two checksums?** CRC32 verifies the ZIP’s declared contents. The journal SHA-256 checks the saved output on recovery even after its compressed input is gone.
- **Why entry-level recovery?** Each supported ZIP member has its own decompression state. Restarting a partial member uses intact input and avoids restoring a DEFLATE stream from arbitrary offsets.
- **Why estimate the peak per entry?** The replacement space for each output is needed before any allocation from its input can be released. Entry order can change the peak.
