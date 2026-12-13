"""Run the Windows application or inspect and recover jobs from a terminal."""

import argparse
import json
import sqlite3
import sys
from dataclasses import asdict

from .archive import ExtractError
from .engine import analyze, delete_consumed, list_jobs, new_job, run
from .formatting import byte_size


def report(plan):
    print(f"Files: {plan.file_count:,}. Compressed: {byte_size(plan.compressed_bytes)}. "
          f"Extracted: {byte_size(plan.extracted_bytes)}.")
    print(f"Free now: {byte_size(plan.free_bytes)}. Additional space needed: {byte_size(plan.required_bytes)}.")
    print(f"Traditional peak: {byte_size(plan.traditional_peak)}. Planned peak: {byte_size(plan.peak)}.")
    print(f"Estimated reclaim: {byte_size(plan.estimated_reclaimed_bytes)}. Fits: {'yes' if plan.fits else 'no'}.")
    for step in plan.steps:
        print(f"  {step.name}  •  write {byte_size(step.output_bytes)}  •  reclaim {byte_size(step.reclaim_bytes)}")


def show_progress(state):
    if state.completed == state.total or state.state != "Extracting":
        print(f"{state.state}  {state.name}  ({state.completed}/{state.total})  reclaimed {byte_size(state.reclaimed)}",
              flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m smartextract", description="Offline Windows ZIP and RAR extraction")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("gui", help="open the desktop application")
    inspect = commands.add_parser("inspect", help="show a read-only storage plan")
    extract = commands.add_parser("extract", help="create and run a job")
    for command in (inspect, extract):
        command.add_argument("archive")
        command.add_argument("destination")
        command.add_argument("--progressive", action="store_true", help="plan to irreversibly consume verified ZIP entries")
    inspect.add_argument("--json", action="store_true", help="write the full plan as JSON")
    extract.add_argument("--confirm-progressive", action="store_true", help="explicitly enable destructive reclamation")
    resume = commands.add_parser("resume", help="continue from a recovery journal")
    resume.add_argument("job")
    resume.add_argument("--confirm-progressive", action="store_true")
    remove = commands.add_parser("delete-archive", help="remove the consumed archive of a completed job")
    remove.add_argument("job")
    remove.add_argument("--confirm-delete", action="store_true")
    commands.add_parser("jobs", help="list saved recovery journals")
    args = parser.parse_args(argv)
    try:
        if args.command in (None, "gui"):
            from .app import main as gui

            return gui()
        if args.command == "inspect":
            plan = analyze(args.archive, args.destination, progressive=args.progressive)
            if args.json:
                print(json.dumps({**asdict(plan), "fits": plan.fits}, indent=2, ensure_ascii=False))
            else:
                report(plan)
            return 0 if plan.fits else 2
        if args.command == "extract":
            job, plan = new_job(args.archive, args.destination, progressive=args.progressive,
                                confirmed=args.confirm_progressive)
            report(plan)
            print(f"Recovery journal: {job}", flush=True)
            run(job, confirmed=args.confirm_progressive, progress=show_progress)
        elif args.command == "resume":
            run(args.job, confirmed=args.confirm_progressive, progress=show_progress)
        elif args.command == "delete-archive":
            delete_consumed(args.job, confirmed=args.confirm_delete)
        elif args.command == "jobs":
            for path, job in list_jobs():
                print(f"{job['status']:14} {path}  {job['archive']}")
        return 0
    except (ExtractError, OSError, sqlite3.Error) as error:
        print(f"SmartExtract: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Stopped. Use the recovery journal to resume.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
