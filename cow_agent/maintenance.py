"""Read-only diagnostics and lease-protected recovery of stale batches."""
import argparse
import json
import time
from pathlib import Path

from cow_agent import history, runner, storage


def recover_folder(folder, cutoff=None, source=None, apply=True):
    if folder.resolve() != folder or folder.is_symlink():
        raise ValueError("Use a real batch directory")
    with history.lease(folder):
        journal = history.Journal(folder)
        info = journal.read(private=True)
        if info["options"].get("remote"):
            return None
        if source and str(source) != info["source"]:
            return None
        if cutoff is not None and info["updated"] > cutoff:
            return None
        candidates = [p.name for p in folder.iterdir() if p.name == "seed" or p.name.startswith("work-")]
        if not candidates and cutoff is not None:
            return None
        if apply:
            runner.recover(journal, info)
            if info["state"] in history.ACTIVE:
                journal.batch("interrupted")
            journal.log("recovery_checked", workspaces=len(candidates))
        return {"path": str(folder), "workspaces": candidates, "applied": apply}


def collect(root, days, apply=False, source=None):
    if days < 1:
        raise ValueError("Retention must be at least one day")
    cutoff = time.time() - days * 86400
    results = []
    for folder in history.directories(root):
        try:
            outcome = recover_folder(folder, cutoff, source, apply)
            if outcome:
                results.append(outcome)
        except BlockingIOError:
            continue
        except runner.FAILURES as error:
            results.append({"path": str(folder), "error": str(error)})
    return results


def main(argv):
    command = argv[0]
    parser = argparse.ArgumentParser(prog="cow-agent " + command)
    if command in ("history", "gc"):
        parser.add_argument("--output", type=Path, default=Path.home() / ".local/state/cow-agent")
        if command == "gc":
            parser.add_argument("--older-than-days", type=int, default=7)
            parser.add_argument("--apply", action="store_true", help="export stranded work and reclaim verified workspaces")
    else:
        parser.add_argument("path", type=Path, metavar="PATH" if command == "storage" else "BATCH")
    args = parser.parse_args(argv[1:])
    if command == "history":
        value = history.list_batches(args.output)
    elif command == "gc":
        value = collect(args.output, args.older_than_days, args.apply)
    elif command == "storage":
        value = storage.measure(args.path)
    else:
        folder = args.path.expanduser().absolute()
        if command == "recover" and recover_folder(folder) is None:
            raise ValueError("Remote dispatch results must be recovered on the original worker")
        if command == "audit":
            value = history.Journal(folder).events()
        else:
            value = history.describe(folder)
    print(json.dumps(value, indent=2))
    return int(command == "gc" and any("error" in item for item in value))
