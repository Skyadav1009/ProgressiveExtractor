"""Plan entry ordering against actual free space and NTFS allocation."""

from collections.abc import Sequence
from dataclasses import dataclass

from . import windows


SAFETY_MARGIN = 16 * 1024 * 1024
SPARSE_GRANULARITY = 64 * 1024


def round_up(value, multiple):
    return (value + multiple - 1) // multiple * multiple


@dataclass(frozen=True)
class Step:
    index: int
    name: str
    output_bytes: int
    reclaim_bytes: int
    begin: int
    end: int
    free_before: int = 0


@dataclass(frozen=True)
class Plan:
    file_count: int
    metadata_sha256: str
    archive_bytes: int
    archive_allocated_bytes: int
    compressed_bytes: int
    extracted_bytes: int
    free_bytes: int
    traditional_required_bytes: int
    required_bytes: int
    estimated_reclaimed_bytes: int
    safety_margin: int
    steps: Sequence[Step]

    @property
    def fits(self):
        return self.free_bytes >= self.required_bytes

    @property
    def traditional_peak(self):
        return self.archive_allocated_bytes + self.traditional_required_bytes

    @property
    def peak(self):
        return self.archive_allocated_bytes + self.required_bytes


def reclaim_span(entry, cluster):
    alignment = max(cluster, SPARSE_GRANULARITY)
    begin = round_up(entry.data_offset, alignment)
    end = (entry.data_offset + entry.compressed_size) // alignment * alignment
    return begin, max(begin, end)


def ordered_steps(steps):
    # Do space-releasing files first, starting with the ones that need the least space.
    # For space-consuming files, the largest release first minimizes peak demand.
    return sorted(steps, key=lambda step: (0, step.output_bytes, step.index) if step.reclaim_bytes >= step.output_bytes
                  else (1, -step.reclaim_bytes, step.index))


def storage_plan(archive, source, free, cluster, *, progressive, safety_margin=SAFETY_MARGIN):
    # Allow for the SQLite journal, temporary metadata and directory updates.
    safety_margin += round_up(len(archive.entries) * 512, cluster)
    steps = []
    for entry in archive.entries:
        begin, end = reclaim_span(entry, cluster) if progressive else (0, 0)
        reclaimed = windows.allocated_bytes(source, begin, end)
        steps.append(Step(entry.index, entry.name, round_up(entry.size, cluster), reclaimed, begin, end))
    ordered = steps if archive.kind == "rar" else ordered_steps(steps)
    retained = required = 0
    sequence = []
    for step in ordered:
        required = max(required, retained + step.output_bytes)
        sequence.append(Step(step.index, step.name, step.output_bytes, step.reclaim_bytes, step.begin, step.end,
                             free - retained))
        retained += step.output_bytes - step.reclaim_bytes
    return Plan(sum(not entry.is_dir for entry in archive.entries), archive.metadata_sha256, archive.logical_size,
                round_up(windows.allocated_bytes(source, 0, archive.logical_size), cluster),
                sum(entry.compressed_size for entry in archive.entries), sum(entry.size for entry in archive.entries),
                free, sum(step.output_bytes for step in steps) + safety_margin, required + safety_margin,
                sum(step.reclaim_bytes for step in steps), safety_margin, tuple(sequence))
