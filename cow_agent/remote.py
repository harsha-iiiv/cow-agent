"""Run disjoint task ranges on provisioned workers using OpenSSH forced commands."""

import argparse
import asyncio
import hashlib
import json
import os
import pwd
import re
import select
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import nullcontext, suppress
from pathlib import Path

from cow_agent import cli, history, workspace
from cow_agent.policy import _read_policy, load_policy


SSH = "ssh"
ENDPOINT = "cow-agent remote worker"
HEADER_LIMIT = 65536
PATCH_LIMIT = 64 * 1024 * 1024
MAX_TASKS = 10000


def encode(message):
    frame = json.dumps(message, allow_nan=False).encode() + b"\n"
    if len(frame) > HEADER_LIMIT:
        raise ValueError("Remote request exceeds 64 KiB")
    return frame


def decode(line):
    if not line.endswith(b"\n") or len(line) > HEADER_LIMIT:
        raise ValueError("Missing or oversized worker response")
    message = json.loads(line)
    if not isinstance(message, dict):
        raise ValueError("Expected a worker protocol object")
    return message


def positive(value, maximum=MAX_TASKS):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"Expected an integer between 1 and {maximum}")
    return value


def worker_config(path):
    if os.environ.get("SSH_ORIGINAL_COMMAND") != ENDPOINT:
        raise ValueError("Worker requires an SSH forced command")
    config = _read_policy(path)
    if not isinstance(config, dict) or not isinstance(config.get("members"), dict):
        raise ValueError("Worker config requires a members mapping")
    if any(not Path(config[name]).is_absolute() for name in ("repository", "policy", "output")):
        raise ValueError("Worker paths must be absolute")
    # Use the authenticated Unix account, never an identity supplied in the request.
    account = pwd.getpwuid(os.geteuid()).pw_name
    role = config["members"].get(account)
    if role not in ("viewer", "runner"):
        raise ValueError("Account has no worker role")
    repo = workspace.git_path(Path(config["repository"]).resolve(strict=True), "--show-toplevel")
    if path.resolve().is_relative_to(repo):
        raise ValueError("Keep the worker config outside the repository")
    return config, repo, account, role


def run_worker_job(argv, repo, deadline):
    """A closed SSH channel requests the CLI's ordinary cancellation and export."""
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)
    with subprocess.Popen(argv, cwd=repo, start_new_session=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        while process.poll() is None:
            if stopping or time.monotonic() >= deadline or select.select([sys.stdin], [], [], 0.2)[0]:
                process.terminate()
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                return 130 if stopping else 124
        return process.returncode


def send(message):
    sys.stdout.buffer.write(encode(message))
    sys.stdout.buffer.flush()


def worker(config_path):
    config, repo, account, role = worker_config(config_path)
    request = decode(sys.stdin.buffer.readline(HEADER_LIMIT + 1))
    base = workspace.git(repo, "rev-parse", "--verify", "HEAD").decode().strip()
    if request == {"action": "info", "version": 1}:
        send({"version": 1, "account": account, "role": role, "base": base})
        return
    if role != "runner" or request.get("action") != "run" or request.get("version") != 1:
        raise ValueError("Worker role or protocol does not permit this operation")
    if request["base"] != base:
        raise ValueError("Worker HEAD differs from dispatcher HEAD")
    count = positive(request["count"], positive(config.get("max_tasks", 100)))
    jobs = positive(request["jobs"], positive(config.get("max_jobs", 8)))
    total = positive(request["total"])
    offset = request["offset"]
    if type(offset) is not int or offset < 0 or offset + count > total:
        raise ValueError("Invalid task range")
    command = request["command"]
    if not isinstance(command, list) or not command or any(
        not isinstance(arg, str) or "\0" in arg for arg in command
    ):
        raise ValueError("Invalid command arguments")

    policy = Path(config["policy"])
    load_policy(repo, policy).authorize(command)
    _, output = cli.repository(repo, Path(config["output"]))
    timeout = positive(config.get("timeout_seconds", 3600), 86400)
    root = Path(tempfile.mkdtemp(prefix="worker-", dir=output))
    argv = [
        sys.executable, "-I", cli.__file__, "--output", str(root), "--policy", str(policy),
        "--count", str(count), "--jobs", str(jobs), "--index-offset", str(offset),
        "--total-count", str(total), "--timeout", str(timeout), "--expected-base", base,
        "--", *command,
    ]
    print(f"cow-agent {account} {root.name} tasks {offset+1}-{offset+count} at {base}", file=sys.stderr)
    code = run_worker_job(argv, repo, time.monotonic() + timeout)
    folders = list(root.glob("batch-*"))
    if len(folders) != 1:
        raise ValueError(f"Worker batch setup failed with status {code}")
    batch = folders[0]
    journal = history.Journal(batch)
    run = journal.read()
    if run["base"] != base or run["source"] != str(repo) or run["count"] != count:
        raise ValueError("Worker checkout changed before preparation")
    journal.log("remote", account=account, role=role, offset=offset, total=total)
    send({"version": 1, "base": base, "run": root.name})
    for task in run["tasks"]:
        number = task["number"]
        path = batch / f"{number}.patch"
        if not task["tree"] or not path.exists():
            continue
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as patch:
            meta = os.fstat(fd)
            if not stat.S_ISREG(meta.st_mode) or meta.st_size > PATCH_LIMIT:
                raise ValueError("Expected a regular patch of at most 64 MiB")
            send({"number": offset + number, "bytes": meta.st_size, "tree": task["tree"],
                  "patch_digest": task["patch_digest"], "code": task["exit_code"]})
            remaining = meta.st_size
            while remaining:
                block = patch.read(min(remaining, 65536))
                if not block:
                    raise ValueError("Worker patch truncated")
                sys.stdout.buffer.write(block)
                remaining -= len(block)
    send({"exit": code if code >= 0 else 128 - code})


async def collect(reader, request, repo, batch, result):
    header = decode(await reader.readline())
    if header.get("version") != 1 or header.get("base") != request["base"]:
        raise ValueError("Unexpected worker version or commit")
    run = header["run"]
    if not isinstance(run, str) or not re.fullmatch(r"worker-[a-z0-9_]+", run):
        raise ValueError("Invalid worker run ID")
    result["run"] = run
    expected = set(range(request["offset"] + 1, request["offset"] + request["count"] + 1))
    while True:
        frame = decode(await reader.readline())
        if "exit" in frame:
            code = frame["exit"]
            if type(code) is not int or not 0 <= code <= 255 or (code == 0 and expected):
                raise ValueError("Worker returned an incomplete result")
            return code
        number = positive(frame["number"])
        size = frame["bytes"]
        if number not in expected or type(size) is not int or not 0 <= size <= PATCH_LIMIT:
            raise ValueError("Unexpected patch number or size")
        code = frame.get("code", 0)
        if type(code) is not int or not -255 <= code <= 255:
            raise ValueError("Unexpected agent exit status")
        if shutil.disk_usage(batch).free < (request.get("min_free_mib", 0) << 20) + size:
            raise ValueError("Insufficient free space to collect the patch")
        expected.remove(number)
        temporary = batch / f"{number}.partial"
        try:
            checksum = hashlib.sha256()
            with temporary.open("xb") as stream:
                while size:
                    block = await reader.readexactly(min(size, 65536))
                    stream.write(block)
                    checksum.update(block)
                    size -= len(block)
                stream.flush()
                os.fsync(stream.fileno())
            if "patch_digest" in frame and checksum.hexdigest() != frame["patch_digest"]:
                raise ValueError("Patch differs from worker's recorded digest")
            tree = await asyncio.to_thread(workspace.verify, repo, request["base"], temporary)
            if tree != frame["tree"]:
                raise ValueError("Patch differs from worker's final tree")
            os.link(temporary, batch / f"{number}.patch")
            history.Journal(batch).task(number, "completed" if code == 0 else "failed", code=code, tree=tree)
            result["patches"].append(number)
        finally:
            temporary.unlink(missing_ok=True)


async def discard_response(process):
    # A cancelled transfer may still have a large patch buffered in the pipe.
    while await process.stdout.read(65536):
        pass
    await process.wait()


async def exchange(host, request, repo, batch, result):
    # All variable arguments travel as JSON over stdin. The remote shell sees a constant.
    process = await asyncio.create_subprocess_exec(
        SSH, "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oForwardAgent=no",
        "-oClearAllForwardings=yes", "-oConnectTimeout=10", "-oServerAliveInterval=10",
        "-oServerAliveCountMax=3", "--", host, ENDPOINT,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    try:
        process.stdin.write(encode(request))
        await process.stdin.drain()
        if request["action"] == "info":
            result["worker"] = decode(await process.stdout.readline())
            code = 0
        else:
            code = await collect(process.stdout, request, repo, batch, result)
        if await process.stdout.read(1) or await process.wait() != 0:
            raise ValueError("Unexpected worker output or transport failure")
        return code
    finally:
        process.stdin.close()
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(discard_response(process), timeout=3)
            except asyncio.TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await discard_response(process)


async def dispatch(args):
    if len(set(args.host)) != len(args.host) or any(
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}", host) for host in args.host
    ):
        raise ValueError("Use distinct SSH config aliases")
    repo = batch = journal = None
    request = {"version": 1, "action": args.action}
    workers = len(args.host)
    if args.action == "run":
        if args.command[:1] == ["--"]:
            args.command.pop(0)
        if not args.command or workers > positive(args.count) or workers > positive(args.jobs):
            raise ValueError("Supply a command and at least one task and slot per worker")
        if args.min_free_mib < 0:
            raise ValueError("Expected a non-negative disk reserve")
        repo, state = cli.repository(".", args.output)
        base = workspace.git(repo, "rev-parse", "--verify", "HEAD").decode().strip()
        batch = Path(tempfile.mkdtemp(prefix="remote-", dir=state))
        journal = history.Journal(batch)
        args.total_count = args.count
        (batch / "base").write_text(base + "\n")
        print(f"Patches {batch}", file=sys.stderr)
        request.update(base=base, command=args.command, total=args.count, min_free_mib=args.min_free_mib)

    results = [{"host": host, "patches": [], "exit": 130} for host in args.host]

    async def shard(index, result):
        work = request.copy()
        if batch:
            count, extra = divmod(args.count, workers)
            jobs, slots = divmod(args.jobs, workers)
            offset = count * index + min(index, extra)
            size = count + (index < extra)
            work.update(count=size, offset=offset, jobs=min(size, jobs + (index < slots)))
            result.update(first=offset + 1, last=offset + size)
            journal.log("dispatch", host=result["host"], first=offset + 1, last=offset + size)
        try:
            result["exit"] = await asyncio.wait_for(
                exchange(result["host"], work, repo, batch, result), timeout=args.timeout,
            )
        except asyncio.TimeoutError:
            result.update(exit=124, error="SSH deadline reached")
        except (OSError, ValueError, KeyError, TypeError, EOFError, subprocess.CalledProcessError) as exc:
            result.update(exit=1, error=str(exc))
        finally:
            if batch:
                journal.log("worker_exit", host=result["host"], code=result["exit"], run=result.get("run"))
                missing = set(range(result["first"], result["last"] + 1)) - set(result["patches"])
                for number in missing:
                    journal.task(number, "interrupted", code=result["exit"])

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        loop.add_signal_handler(sig, asyncio.current_task().cancel)
    with history.lease(batch, create=True) if batch else nullcontext():
        if journal:
            journal.create(repo, base, args)
            journal.batch("running")
        try:
            await asyncio.gather(*(shard(i, result) for i, result in enumerate(results)))
        finally:
            code = next((result["exit"] for result in results if result["exit"]), 0)
            summary = json.dumps(results, indent=2)
            if batch:
                (batch / "report.json").write_text(summary + "\n")
                journal.batch("completed" if code == 0 else "failed", code)
            print(summary)
    return code


def main(argv):
    parser = argparse.ArgumentParser(prog="cow-agent remote", description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    endpoint = actions.add_parser("worker", help="SSH forced command for a provisioned host")
    endpoint.add_argument("--config", required=True, type=Path)
    info = actions.add_parser("info", help="Check SSH identity, access and HEAD")
    run = actions.add_parser("run", help="Split tasks across SSH hosts")
    for command in (info, run):
        command.add_argument("--host", action="append", required=True, help="SSH config alias, repeatable")
        command.add_argument("--timeout", type=int, default=3660, help="host deadline in seconds")
    run.add_argument("-n", "--count", type=int, default=1)
    run.add_argument("-j", "--jobs", type=int, default=8)
    run.add_argument("--min-free-mib", type=int, default=512, help="retain this much space when collecting patches")
    run.set_defaults(remote=True, install=False, index_offset=0, retries=0, memory_per_job_mib=0,
                     adaptive=False, mcp_worker=False, disk_budget_mib=0, policy=None)
    cli.output_argument(run)
    run.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    try:
        if args.action == "worker":
            worker(args.config)
            return 0
        positive(args.timeout, 172800)
        return asyncio.run(dispatch(args))
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 130
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError, sqlite3.Error) as exc:
        print(f"cow-agent remote: {exc}", file=sys.stderr)
        return 1
