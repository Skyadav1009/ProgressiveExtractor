"""Execute a Windows extraction plan with a durable commit before each reclaim."""

import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from hashlib import sha256
from functools import partial
from pathlib import Path
from threading import Condition

from . import windows
from .archive import BLOCK, ExtractError, Interrupted, extract_entry, inspect
from .journal import Journal, job_summary
from .plan import SAFETY_MARGIN, reclaim_span, round_up, storage_plan
from .rar import Reader, SIGNATURE, inspect_rar


JOB_ID = re.compile(r"[0-9a-f]{32}")
DIGEST = re.compile(r"[0-9a-f]{64}")


def jobs_directory():
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "FlowDrop" / "SmartExtract" / "jobs"


@dataclass(frozen=True)
class Progress:
    name: str
    completed: int
    total: int
    written: int
    expected: int
    reclaimed: int
    speed: float
    state: str


class Control:
    def __init__(self):
        self.condition = Condition()
        self.paused = self.cancelled = False

    def pause(self, paused):
        with self.condition:
            self.paused = paused
            self.condition.notify_all()

    def cancel(self):
        with self.condition:
            self.cancelled = True
            self.condition.notify_all()

    def check(self):
        with self.condition:
            self.condition.wait_for(lambda: self.cancelled or not self.paused)
            if self.cancelled:
                raise Interrupted("Extraction stopped. Resume this job to continue from its last verified file.")


def target_stat(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def regular_identity(opened):
    details = os.fstat(opened.fileno())
    if details.st_nlink != 1 or not details.st_ino:
        raise ExtractError("Choose regular files with a stable NTFS identifier and no additional hard links.")
    return windows.identity(opened)


@contextmanager
def open_archive(source, destination, progressive, *, writable=False, removable=False):
    with windows.locked_directory(source.parent), windows.locked_directory(destination):
        source_volume, dest_volume = windows.volume(source), windows.volume(destination)
        if source_volume.filesystem != "NTFS" or dest_volume.filesystem != "NTFS":
            raise ExtractError("The archive and output folder must be on local NTFS volumes.")
        if progressive and (not source_volume.sparse or source_volume.identifier != dest_volume.identifier):
            raise ExtractError("Progressive extraction requires the archive and output on the same sparse-capable NTFS volume.")
        with windows.file(source, writable=writable, removable=removable) as opened:
            if progressive and windows.attributes(windows.handle_for(opened)) & (windows.ENCRYPTED | windows.COMPRESSED):
                raise ExtractError("Progressive extraction requires a ZIP without NTFS compression or EFS encryption.")
            yield opened, dest_volume.cluster


def verify_targets(archive, destination):
    checked_dirs = set()
    for entry in archive.entries:
        for length in range(1, len(entry.parts) + 1):
            path = destination.joinpath(*entry.parts[:length])
            folder = length < len(entry.parts) or entry.is_dir
            if folder and path in checked_dirs:
                continue
            info = target_stat(path)
            if info is None:
                break
            flags = info.st_file_attributes
            if not folder or not flags & windows.DIRECTORY or flags & windows.REPARSE_POINT:
                raise ExtractError(f"Output path already exists or is unsafe: {path}")
            checked_dirs.add(path)


def inspect_archive(path, opened, progressive):
    opened.seek(0)
    if opened.read(len(SIGNATURE)) == SIGNATURE:
        if progressive:
            raise ExtractError("RAR archives use safe extraction. Turn progressive mode off and inspect again.")
        return inspect_rar(path, os.fstat(opened.fileno()).st_size)
    return inspect(opened)


def analyze(source, destination, *, progressive=False):
    source, destination = windows.local_path(source), windows.local_path(destination)
    with open_archive(source, destination, progressive) as (opened, cluster):
        if progressive:
            regular_identity(opened)
        archive = inspect_archive(source, opened, progressive)
        verify_targets(archive, destination)
        return storage_plan(archive, opened, shutil.disk_usage(destination).free, cluster, progressive=progressive)


def new_job(source, destination, *, progressive=False, confirmed=False, registry=None, reviewed_metadata=None):
    if progressive and not confirmed:
        raise ExtractError("Explicit confirmation is required to consume the source ZIP.")
    source, destination = windows.local_path(source), windows.local_path(destination)
    directory = windows.local_path(registry if registry is not None else jobs_directory())
    with open_archive(source, destination, progressive) as (opened, cluster):
        archive = inspect_archive(source, opened, progressive)
        if reviewed_metadata is not None and reviewed_metadata != archive.metadata_sha256:
            raise ExtractError("The archive metadata changed after the dry-run. Inspect it again before extracting.")
        verify_targets(archive, destination)
        report = storage_plan(archive, opened, shutil.disk_usage(destination).free, cluster, progressive=progressive)
        if not report.fits:
            raise ExtractError(f"This plan needs {report.required_bytes:,} free bytes. Only {report.free_bytes:,} are available.")
        identifier = uuid.uuid4().hex
        path = directory / f"{identifier}.sqlite3"
        job = {
            "id": identifier, "archive": str(source), "destination": str(destination),
            "archive_identity": regular_identity(opened) if progressive else windows.identity(opened),
            "metadata_sha256": archive.metadata_sha256, "progressive": progressive,
            "order": [step.index for step in report.steps], "cluster": cluster,
            "status": "pending", "created": time.time(),
        }
        with windows.locked_directory(directory, create=True):
            with windows.file(path, writable=True, create=True):
                pass
            with Journal(path, create=True) as journal:
                journal.initialize(job, len(archive.entries))
        return path, report


def validate_job_path(path):
    path = windows.local_path(path)
    if path.suffix != ".sqlite3" or not JOB_ID.fullmatch(path.stem):
        raise ExtractError("Select a SmartExtract .sqlite3 job file.")
    return path


@contextmanager
def open_job(path):
    path = validate_job_path(path)
    with windows.locked_directory(path.parent), windows.job_lock(path.with_suffix(".lock")):
        info = target_stat(path)
        if info is None or info.st_file_attributes & (windows.DIRECTORY | windows.REPARSE_POINT) or info.st_nlink != 1:
            raise ExtractError("The selected journal must be a regular SmartExtract job file.")
        with Journal(path) as journal:
            job = journal.job()
            if job.get("id") != path.stem or type(job.get("progressive")) is not bool:
                raise ExtractError("Invalid SmartExtract job details.")
            yield journal, job


def check_archive(source, opened, job, cluster):
    archive = inspect_archive(source, opened, job["progressive"])
    identity = regular_identity(opened) if job["progressive"] else windows.identity(opened)
    if identity != job["archive_identity"] or archive.metadata_sha256 != job["metadata_sha256"] or cluster != job["cluster"]:
        raise ExtractError("The archive identity, metadata or destination volume changed since inspection.")
    order = job["order"] if archive.kind == "rar" else sorted(job["order"])
    if order != list(range(len(archive.entries))):
        raise ExtractError("The journal's entry order does not match the archive.")
    return archive


def check_digest(opened, entry, row, control):
    if not row["digest"] or not DIGEST.fullmatch(row["digest"]):
        raise ExtractError(f"The journal has no valid checksum for {entry.name}.")
    identity = regular_identity(opened)
    if identity != json.loads(row["identity"] or "null") or identity[2] != entry.size:
        raise ExtractError(f"The saved file identity or size changed: {entry.name}")
    digest = sha256()
    while data := opened.read(BLOCK):
        control.check()
        digest.update(data)
    if digest.hexdigest() != row["digest"]:
        raise ExtractError(f"The saved file checksum changed: {entry.name}")


def staging_path(work, name):
    if not name or not JOB_ID.fullmatch(name):
        raise ExtractError("Invalid staging file reference in the recovery journal.")
    return work / (name + ".part")


def ensure_space(destination, needed):
    available = shutil.disk_usage(destination).free
    required = needed + SAFETY_MARGIN
    if available < required:
        raise ExtractError(f"Insufficient free space before the next file. Need {required:,} bytes, have {available:,} bytes.")


def write_pending(extract, journal, row, work, target, entry, cluster, checkpoint):
    if target_stat(target) is not None:
        raise ExtractError(f"Output file already exists: {target}")
    name = row["staging"] or uuid.uuid4().hex
    stage = staging_path(work, name)
    with windows.file(stage, writable=True, create=row["staging"] is None) as destination:
        identity = regular_identity(destination)
        if row["staging"] is None:
            journal.update(entry.index, staging=name, identity=json.dumps(identity))
        elif identity[:2] != (json.loads(row["identity"] or "null") or [])[:2]:
            raise ExtractError(f"The partial file was replaced: {entry.name}")
        # Truncating a known partial file is safe because the compressed entry is intact.
        estimated_partial = min(identity[2], entry.size)
        ensure_space(target.parent, max(0, round_up(entry.size, cluster) - estimated_partial))
        destination.truncate(0)
        ensure_space(target.parent, round_up(entry.size, cluster))
        digest = extract(entry, destination, checkpoint)
        os.fsync(destination.fileno())
        journal.update(entry.index, phase="prepared", digest=digest, identity=json.dumps(regular_identity(destination)))


def finalize_prepared(row, work, target, entry):
    stage = staging_path(work, row["staging"])
    staged = target_stat(stage) is not None
    finalized = target_stat(target) is not None
    if staged == finalized:
        raise ExtractError(f"Expected exactly one prepared or finalized file for {entry.name}.")
    if staged:
        with windows.file(stage) as opened:
            if regular_identity(opened) != json.loads(row["identity"] or "null"):
                raise ExtractError(f"The prepared file identity or size changed: {entry.name}")
        windows.finalize(stage, target)


def commit_file(source, journal, row, target, entry, cluster, progressive, control):
    # Keep the exact finalized file locked throughout verification and source reclamation.
    with windows.file(target, writable=True) as output:
        check_digest(output, entry, row, control)
        os.fsync(output.fileno())
        if not progressive:
            journal.update(entry.index, phase="done")
            return 0
        begin, end = reclaim_span(entry, cluster)
        current = windows.allocated_bytes(source, begin, end)
        if row["phase"] != "reclaiming":
            initial = current
            journal.update(entry.index, phase="reclaiming", allocated_before=initial)
        else:
            initial = row["allocated_before"]
            if current > initial:
                raise ExtractError(f"The source allocation changed unexpectedly for {entry.name}.")
        if current:
            windows.reclaim(source, begin, end)
        remaining = windows.allocated_bytes(source, begin, end)
        if remaining > current:
            raise ExtractError(f"NTFS allocation verification failed for {entry.name}.")
        journal.update(entry.index, phase="done", allocated_after=remaining)
        return initial - remaining


def verify_completed(source, destination, entry, row, cluster, progressive, control):
    target = destination.joinpath(*entry.parts)
    if entry.is_dir:
        with windows.locked_directory(target):
            return
    with windows.locked_directory(target.parent), windows.file(target) as output:
        check_digest(output, entry, row, control)
    if progressive and windows.allocated_bytes(source, *reclaim_span(entry, cluster)) != row["allocated_after"]:
        raise ExtractError(f"The allocation of a consumed ZIP entry has changed: {entry.name}")


def run(path, *, control=None, progress=lambda state: None, confirmed=False):
    control = control or Control()
    with open_job(path) as (journal, job):
        progressive = job["progressive"]
        if progressive and not confirmed:
            raise ExtractError("Confirm progressive extraction before opening this job for writing.")
        if job["status"] in ("deleted", "delete_pending"):
            raise ExtractError("This job is finished and its archive was selected for removal.")
        source, destination = windows.local_path(job["archive"]), windows.local_path(job["destination"])
        work = destination / (".flowdrop-work-" + job["id"])
        with open_archive(source, destination, progressive, writable=progressive) as (opened, cluster):
            archive = check_archive(source, opened, job, cluster)
            rows = journal.entries()
            if set(rows) != set(job["order"]):
                raise ExtractError("The recovery journal is missing archive entries.")
            for entry in archive.entries:
                if rows[entry.index]["phase"] == "done":
                    control.check()
                    progress(Progress(entry.name, 0, len(rows), 0, entry.size, 0, 0, "Checking recovery"))
                    verify_completed(opened, destination, entry, rows[entry.index], cluster, progressive, control)
            if progressive:
                windows.mark_sparse(opened)
            decoder = Reader(source) if archive.kind == "rar" else nullcontext()
            with windows.locked_directory(work, create=True), decoder as reader:
                extract = reader.extract if reader else partial(extract_entry, opened)
                return execute(opened, archive, journal, job, rows, destination, work, control, progress, extract)


def execute(source, archive, journal, job, rows, destination, work, control, progress, extract):
    progressive = job["progressive"]
    cluster = job["cluster"]
    done = sum(row["phase"] == "done" for row in rows.values())
    reclaimed = sum(row["allocated_before"] - row["allocated_after"] for row in rows.values() if row["phase"] == "done")
    expected = sum(entry.size for entry in archive.entries)
    written = sum(entry.size for entry in archive.entries if rows[entry.index]["phase"] == "done")
    restarted_at = time.monotonic()
    resumed_bytes = written
    last_update = 0.0
    journal.set_job("status", "running")
    try:
        for index in job["order"]:
            control.check()
            row = rows[index]
            if row["phase"] == "done":
                continue
            entry = archive.entries[index]
            target = destination.joinpath(*entry.parts)

            def checkpoint(size, *, force=False, state="Extracting"):
                nonlocal last_update
                control.check()
                now = time.monotonic()
                if force or now - last_update >= 0.15:
                    speed = (written + size - resumed_bytes) / max(now - restarted_at, 0.001)
                    progress(Progress(entry.name, done, len(rows), written + size, expected, reclaimed, speed, state))
                    last_update = now
                    control.check()

            checkpoint(0, force=True)
            if entry.is_dir:
                if row["phase"] != "pending":
                    raise ExtractError(f"Unexpected journal phase for directory {entry.name}.")
                extract(entry, None, checkpoint)
                with windows.locked_directory(target, create=True):
                    journal.update(index, phase="done")
            else:
                with windows.locked_directory(target.parent, create=True):
                    if row["phase"] == "pending":
                        write_pending(extract, journal, row, work, target, entry, cluster, checkpoint)
                        row = journal.entry(index)
                    checkpoint(entry.size, force=True, state="Verifying")
                    if row["phase"] == "prepared":
                        finalize_prepared(row, work, target, entry)
                    if row["phase"] not in ("prepared", "reclaiming"):
                        raise ExtractError(f"Unexpected journal phase for {entry.name}.")
                    reclaimed += commit_file(source, journal, row, target, entry, cluster, progressive, control)
            written += entry.size
            done += 1
        journal.set_job("status", "complete")
    except (Exception, KeyboardInterrupt):
        try:
            journal.set_job("status", "interrupted")
        except (OSError, sqlite3.Error):
            pass  # Per-entry states still describe recovery if the journal disk is full.
        raise
    result = Progress("", done, len(rows), written, expected, reclaimed, 0, "Complete")
    progress(result)
    return result


def delete_consumed(path, *, confirmed=False):
    if not confirmed:
        raise ExtractError("Explicit confirmation is required to delete the consumed ZIP.")
    with open_job(path) as (journal, job):
        if not job["progressive"] or job["status"] not in ("complete", "delete_pending"):
            raise ExtractError("Only a completed progressive job can remove a consumed archive.")
        source, destination = windows.local_path(job["archive"]), windows.local_path(job["destination"])
        if job["status"] == "delete_pending" and target_stat(source) is None:
            journal.set_job("status", "deleted")
            return
        with open_archive(source, destination, True, removable=True) as (opened, cluster):
            archive = check_archive(source, opened, job, cluster)
            rows = journal.entries()
            if set(rows) != set(job["order"]) or any(row["phase"] != "done" for row in rows.values()):
                raise ExtractError("The journal contains unfinished entries.")
            for entry in archive.entries:
                verify_completed(opened, destination, entry, rows[entry.index], cluster, True, Control())
            journal.set_job("status", "delete_pending")
            windows.delete_open_file(opened)
        journal.set_job("status", "deleted")


def list_jobs(registry=None):
    directory = Path(registry) if registry is not None else jobs_directory()
    for path in directory.glob("*.sqlite3"):
        if JOB_ID.fullmatch(path.stem):
            try:
                yield path, job_summary(path)
            except (OSError, ValueError, sqlite3.Error):
                continue
