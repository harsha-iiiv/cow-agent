"""Inspect and recover batch results using private Git indexes and object stores."""

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections import defaultdict
from itertools import combinations
from pathlib import Path

from cow_agent.history import Journal
from cow_agent.workspace import export, git, init_repo, prepare, replay


def regular(path):
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
    finally:
        os.close(parent)
    stream = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        stream.close()
        raise ValueError(f"Expected a regular file at {path}")
    return stream


def copy_patch(path, target):
    # Replay and restore the same bytes even if a writer replaces the original.
    with regular(path) as src, target.open("xb") as dst:
        shutil.copyfileobj(src, dst)


def verify_patch(repo, base, patch, expected):
    tree = replay(repo, base, patch)
    if expected is not None and tree != expected:
        raise ValueError(f"{patch.name} differs from its recorded Git tree")
    raw = git(repo, "diff", "--cached", "--raw", "-z", "--no-renames", base, "--")
    entries = raw.split(b"\0")[:-1]
    paths = []
    for header, name in zip(entries[::2], entries[1::2]):
        if header.split()[1] in (b"120000", b"160000"):
            raise ValueError(f"Refusing link or submodule change at {os.fsdecode(name)!r}")
        paths.append(os.fsdecode(name))
    return tree, paths


def overlapping_pairs(owners):
    pairs = defaultdict(set)
    for name, agents in owners.items():
        for pair in combinations(agents, 2):
            pairs[pair].add(name)
        # A new file can also block another patch that creates a directory.
        for parent in Path(name).parents:
            for other in owners.get(str(parent), ()):
                for agent in agents:
                    if agent != other:
                        pairs[tuple(sorted((agent, other)))].update((name, str(parent)))
    return pairs


class Batch:
    def __init__(self, folder):
        self.folder = folder.expanduser().absolute()
        self.journal = Journal(self.folder)
        info = self.journal.read()
        self.source = Path(info["source"])
        self.base = info["base"]
        self.trees = {task["number"]: task["tree"] for task in info["tasks"]}
        if self.source.resolve(strict=True) != self.source or (self.source / ".git").is_symlink():
            raise ValueError("Refusing linked source repository")
        if self.folder.is_relative_to(self.source):
            raise ValueError("Expected a batch outside the source repository")
        if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", self.base):
            raise ValueError("Invalid batch commit")
        with regular(self.folder / "base") as stream:
            if stream.read(128).strip() != self.base.encode():
                raise ValueError("Batch base differs from its journal")

    def conflicts(self, temp):
        repo = temp / "repo"
        init_repo(self.source, repo, self.base)
        owners = defaultdict(list)
        trees = {}
        missing = []
        for number, expected in self.trees.items():
            patch = temp / f"{number}.patch"
            try:
                copy_patch(self.folder / patch.name, patch)
            except FileNotFoundError:
                missing.append(number)
                continue
            trees[number], paths = verify_patch(repo, self.base, patch, expected)
            for name in paths:
                owners[name].append(number)

        overlaps = []
        conflicts = []
        for (first, second), files in sorted(overlapping_pairs(owners).items()):
            pair = {"agents": [first, second], "files": sorted(files)}
            overlaps.append(pair)
            git(repo, "read-tree", trees[first])
            try:
                # --check alone misses file/directory collisions during index updates.
                git(repo, "apply", "--cached", "--whitespace=nowarn", temp / f"{second}.patch",
                    stderr=subprocess.PIPE)
            except subprocess.CalledProcessError as error:
                conflicts.append(dict(pair, error=os.fsdecode(error.stderr).strip()))
        return {"base": self.base, "patches": list(trees), "missing": missing,
                "overlaps": overlaps, "conflicts": conflicts}

    def snapshot_path(self, number, name):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name):
            raise ValueError("Use a 1-64 character snapshot name starting with a letter or digit")
        return self.folder / "snapshots" / f"{number}-{name}.patch"

    def snapshot(self, temp, number, name):
        target = self.snapshot_path(number, name)
        target.parent.mkdir(mode=0o700, exist_ok=True)
        if target.parent.is_symlink() or os.path.lexists(target):
            raise ValueError(f"Linked snapshot directory or existing snapshot at {target}")
        patch = temp / target.name
        work = self.folder / f"work-{number}"
        if os.path.lexists(work):
            before = work.lstat()
            if not stat.S_ISDIR(before.st_mode):
                raise ValueError(f"Expected a workspace directory at {work}")
            expected = export(work, self.base, patch, self.source)
            after = work.lstat()
            if not os.path.samestat(before, after) or before.st_mtime_ns != after.st_mtime_ns:
                raise ValueError("Workspace changed during snapshot. Retry with a stable workspace.")
        else:
            copy_patch(self.folder / f"{number}.patch", patch)
            expected = self.trees[number]
        repo = temp / "repo"
        init_repo(self.source, repo, self.base)
        tree, _ = verify_patch(repo, self.base, patch, expected)
        patch.chmod(0o400)
        with patch.open("rb") as stream:
            os.fsync(stream.fileno())
        # Publish atomically without replacing a concurrent snapshot of the same name.
        fd = os.open(target.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with self.journal.connect(write=True) as db:
                self.journal.event(db, "snapshot", number, name=name, tree=tree)
                os.link(patch, target.name, dst_dir_fd=fd)
        finally:
            os.close(fd)
        return {"agent": number, "base": self.base, "tree": tree, "patch": str(target)}

    def restore(self, temp, number, dest, name):
        dest = dest.expanduser()
        parent = dest.parent.resolve(strict=True)
        if parent != Path(os.path.abspath(dest.parent)) or os.path.lexists(dest):
            raise ValueError("Choose a new destination under an existing unlinked directory")
        dest = parent / dest.name
        if dest.is_relative_to(self.source) or dest.is_relative_to(self.folder):
            raise ValueError("Restore outside the source and batch directories")
        if dest.parent.stat().st_dev != self.source.stat().st_dev:
            raise ValueError("Restore on the same volume as the source repository")
        path = self.folder / f"{number}.patch"
        expected = self.trees[number]
        if name is not None:
            path = self.snapshot_path(number, name)
            expected = next((row["details"]["tree"] for row in reversed(self.journal.events())
                             if row["event"] == "snapshot" and row["number"] == number
                             and row["details"]["name"] == name), None)
            if expected is None:
                raise ValueError(f"Unknown snapshot {name} for agent {number}")

        patch = temp / path.name
        copy_patch(path, patch)
        repo = temp / "repo"
        init_repo(self.source, repo, self.base)
        tree, _ = verify_patch(repo, self.base, patch, expected)
        # Reserve DEST exclusively. Never recursively remove a user-selected path.
        dest.mkdir(mode=0o700)
        prepare(self.source, dest, self.base, caches=False)
        if patch.stat().st_size:
            git(dest, "update-index", "--refresh")
            git(dest, "apply", "--index", "--whitespace=nowarn", patch)
        if git(dest, "write-tree").decode().strip() != tree:
            raise ValueError("Restored checkout differs from the verified patch")
        self.journal.log("restore", number=number, name=name, tree=tree)
        return {"agent": number, "base": self.base, "tree": tree, "dest": str(dest)}


def main(argv):
    parser = argparse.ArgumentParser(prog="cow-agent")
    commands = parser.add_subparsers(dest="command", required=True)
    descriptions = {
        "conflicts": "Check overlapping pairs of final patches in agent number order.",
        "snapshot": "Save a verified patch from a workspace or its final result.",
        "restore": "Stage a verified patch in a new checkout at the batch commit.",
    }
    for command, description in descriptions.items():
        sub = commands.add_parser(command, description=description)
        sub.add_argument("batch", type=Path, help="batch directory")
        if command != "conflicts":
            sub.add_argument("agent", type=int, help="one-based agent number")
        if command == "snapshot":
            sub.add_argument("name", help="new snapshot name for this agent")
        elif command == "restore":
            sub.add_argument("dest", type=Path, help="new path on the source volume")
            sub.add_argument("--snapshot", dest="name", help="use this snapshot (default: final patch)")
    args = parser.parse_args(argv)
    # A caller may be inside a Git hook with the source index exported.
    for key in git(".", "rev-parse", "--local-env-vars").decode().splitlines():
        os.environ.pop(key, None)
    os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                      GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1")
    batch = Batch(args.batch)
    if args.command != "conflicts" and args.agent not in batch.trees:
        raise ValueError("Unknown agent number")
    with tempfile.TemporaryDirectory(dir=batch.folder, prefix=".patches-") as directory:
        temp = Path(directory)
        if args.command == "conflicts":
            result = batch.conflicts(temp)
        elif args.command == "snapshot":
            result = batch.snapshot(temp, args.agent, args.name)
        else:
            result = batch.restore(temp, args.agent, args.dest, args.name)
    print(json.dumps(result))
    return 0
