"""Journaled execution, recovery and bounded retries."""
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from cow_agent.history import Journal, fingerprint, lease
from cow_agent.policy import load_policy
from cow_agent.scheduler import Governor, execute
from cow_agent.storage import clone, remove_tree
from cow_agent.usage import read_usage
from cow_agent.workspace import export, git, prepare, relocate_venv, verify


FAILURES = (OSError, subprocess.SubprocessError, ValueError, sqlite3.Error)
RETRYABLE = {"pending", "starting", "running", "retrying", "cancelled", "recovered", "paused"}


def environment(work):
    env = dict(os.environ, PWD=str(work), UV_LINK_MODE="clone", npm_config_package_import_method="clone")
    active = env.pop("VIRTUAL_ENV", None)
    if active:
        env["PATH"] = os.pathsep.join(p for p in env["PATH"].split(os.pathsep) if p != active + "/bin")
    env.pop("UV_PROJECT_ENVIRONMENT", None)
    env.pop("CARGO_TARGET_DIR", None)
    if (work / ".venv/bin/python").exists():
        env["VIRTUAL_ENV"] = str(work / ".venv")
        env["PATH"] = str(work / ".venv/bin") + os.pathsep + env["PATH"]
    return env


def recover(journal, info):
    """Reconcile after a crash, while exclusively holding the original lease."""
    folder = journal.folder
    source, base = Path(info["source"]), info["base"]
    for row in info["tasks"]:
        n = row["number"]
        work, patch = folder / f"work-{n}", folder / f"{n}.patch"
        if row["pid"]:
            try:
                os.killpg(row["pid"], 0)
            except ProcessLookupError:
                pass
            else:
                raise ValueError(f"Process group {row['pid']} may still own {work}")
        has_work = work.exists()
        if os.path.lexists(patch):
            tree = verify(source, base, patch, row["patch_digest"])
            if row["tree"] and row["tree"] != tree:
                raise ValueError(f"Modified result: {patch}")
            if has_work:
                with tempfile.TemporaryDirectory(dir=folder) as tmp:
                    if export(work, base, Path(tmp) / "check.patch", source) != tree:
                        raise ValueError(f"New edits in {work}, keeping both versions")
            if row["tree"] is None:
                journal.task(n, "recovered", tree=tree)
        elif row["tree"]:
            # A crash can land between archiving a retry and recording its next attempt.
            archive = folder / "attempts" / f"{n}-{row['attempt']}.patch"
            if has_work or row["state"] not in RETRYABLE or archive.parent.is_symlink() or not archive.is_file():
                raise ValueError(f"Missing verified result: {patch}")
            if verify(source, base, archive, row["patch_digest"]) != row["tree"]:
                raise ValueError(f"Modified result: {archive}")
        elif has_work:
            tree = export(work, base, patch, source)
            journal.task(n, "recovered", tree=tree)
        if has_work:
            remove_tree(work)
    seed = folder / "seed"
    if seed.exists():
        remove_tree(seed)


class Run:
    def __init__(self, args, source, base, journal, policy, fd):
        self.args = args
        self.source = source
        self.base = base
        self.journal = journal
        self.folder = journal.folder
        self.seed = self.folder / "seed"
        self.policy = policy
        self.fd = fd
        self.stop = threading.Event()
        self.governor = Governor(self.folder, args)

    def setup(self, work, command):
        code = execute(work, command, environment(work), self.policy, self.stop,
                       self.args.timeout, self.fd, governor=self.governor)
        if code:
            raise ValueError(f"{command[0]} preparation exited {code}")

    def run_task(self, row):
        n = row["number"]
        work = self.folder / f"work-{n}"
        patch = self.folder / f"{n}.patch"
        attempt = row["attempt"]
        try:
            for retry in range(self.args.retries + 1):
                if self.stop.is_set() or self.governor.low_disk():
                    return
                if patch.exists():
                    archive = self.folder / "attempts"
                    archive.mkdir(mode=0o700, exist_ok=True)
                    if archive.is_symlink():
                        raise ValueError("Unsafe attempts directory")
                    target = archive / f"{n}-{attempt}.patch"
                    if target.exists():
                        raise ValueError(f"Attempt already archived at {target}")
                    patch.rename(target)
                attempt += 1
                self.journal.task(n, "starting", attempt=attempt)
                clone(self.seed, work)
                for rel in self.envs:
                    relocate_venv(work / rel, (self.source, self.seed), work)
                env = environment(work)
                report = work / ".cow-usage.json"
                env.update(AGENT_INDEX=str(n + self.args.index_offset),
                           AGENT_COUNT=str(self.args.total_count or self.args.count),
                           AGENT_ATTEMPT=str(attempt), COW_USAGE_FILE=str(report))

                def started(pid):
                    self.journal.task(n, "running", attempt=attempt, pid=pid)

                try:
                    code = execute(work, self.args.command, env, self.policy, self.stop,
                                   self.args.timeout, self.fd, governor=self.governor, on_start=started,
                                   interactive=self.args.count == 1 and not self.policy.enabled)
                except (OSError, ValueError) as error:
                    print(f"[{n}] {error}", file=sys.stderr)
                    code = 1
                usage = read_usage(report)
                tree = export(work, self.base, patch, self.source)
                state = "completed" if code == 0 else "failed"
                if self.stop.is_set() and code == 130:
                    state = "cancelled"
                elif code == 75 and self.governor.paused.is_set():
                    state = "paused"
                elif code and retry < self.args.retries:
                    state = "retrying"
                elif code == 124:
                    state = "timed_out"
                self.journal.task(n, state, code=code, attempt=attempt, tree=tree, usage=usage)
                remove_tree(work)
                print(f"[{n}] attempt {attempt} exit {code}  {patch}", file=sys.stderr, flush=True)
                if state != "retrying":
                    return
                self.stop.wait(min(2 ** retry, 30))
        except FAILURES as error:
            print(f"[{n}] {error}. Inspect {work}", file=sys.stderr)
            self.journal.task(n, "recovery_required", code=1)

    def run(self):
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, lambda *_: self.stop.set())
        rows = self.journal.read()["tasks"]
        ready = [row for row in rows if row["state"] in RETRYABLE]
        if ready and self.governor.low_disk():
            return self.finish("paused", 75)
        self.journal.batch("running")
        try:
            if ready:
                try:
                    self.envs = prepare(self.source, self.seed, self.base, self.args.install, setup=self.setup)
                except ValueError:
                    if self.stop.is_set():
                        return self.finish("cancelled", 130)
                    if self.governor.paused.is_set():
                        return self.finish("paused", 75)
                    raise
                self.governor.schedule(ready, self.run_task, self.stop)
        finally:
            if self.seed.exists():
                remove_tree(self.seed)
        if self.stop.is_set():
            return self.finish("cancelled", 130)
        rows = self.journal.read()["tasks"]
        if any(row["state"] in RETRYABLE for row in rows):
            return self.finish("paused", 75)
        for row in rows:
            if row["exit_code"]:
                code = row["exit_code"]
                return self.finish("failed", code if code > 0 else 128 - code)
        return self.finish("completed", 0)

    def finish(self, state, code):
        self.journal.batch(state, code)
        if state == "paused":
            print(f"Disk reserve reached. Free space and resume {self.folder}", file=sys.stderr)
        return code


def run(args, source, output):
    resume = args.resume is not None
    if resume:
        folder = args.resume.absolute()
        if folder.resolve() != folder or folder.is_relative_to(source):
            raise ValueError("Use a real batch directory outside the repository")
    else:
        policy = load_policy(source, args.policy)
        policy.authorize(args.command, install=args.install, mcp=args.mcp_worker)
        base = git(source, "rev-parse", "--verify", "HEAD").decode().strip()
        if args.expected_base and base != args.expected_base:
            raise ValueError("Source revision differs from the requested commit")
        if args.retention_days:
            from cow_agent.maintenance import collect
            for result in collect(output, args.retention_days, apply=True, source=source):
                print(f"Retention: {result}", file=sys.stderr)
        folder = Path(tempfile.mkdtemp(prefix="batch-", dir=output))
    journal = Journal(folder)
    with lease(folder, create=not resume) as fd:
        if resume:
            info = journal.read(private=True)
            if Path(info["source"]) != source or info["options"]["remote"]:
                raise ValueError("Resume from the original local repository")
            if fingerprint(args.command) != info["command_hash"]:
                raise ValueError("Resume needs the original command and arguments after --")
            base = info["base"]
            if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", base) or (args.expected_base and args.expected_base != base):
                raise ValueError("Unexpected batch base commit")
            args.count = info["count"]
            args.jobs = args.jobs or info["jobs"]
            for key in ("timeout", "retries", "min_free_mib", "disk_budget_mib", "adaptive", "memory_per_job_mib"):
                if getattr(args, key) is None:
                    setattr(args, key, info["options"][key])
            for key in ("index_offset", "total_count", "install", "mcp_worker"):
                setattr(args, key, info["options"][key])
            original = info["options"]["policy"]
            if original:
                args.policy = Path(original)
            policy = load_policy(source, args.policy)
            policy.authorize(args.command, install=args.install, mcp=args.mcp_worker)
        else:
            (folder / "base").write_text(base + "\n")
            journal.create(source, base, args)
        print(f"Base {base}\nPatches {folder}", file=sys.stderr, flush=True)
        try:
            if resume:
                journal.batch("recovering")
                recover(journal, info)
            return Run(args, source, base, journal, policy, fd).run()
        except FAILURES:
            journal.batch("failed", 1)
            raise
