"""Command line interface for local and distributed copy-on-write batches."""

import argparse
import importlib.metadata
import math
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

# Worker processes run this file with python -I from another repository.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cow_agent import runner
from cow_agent.workspace import git, git_path


def version():
    try:
        return importlib.metadata.version("cow-agent-cli")
    except importlib.metadata.PackageNotFoundError:
        return "source checkout"


def output_argument(parser):
    parser.add_argument("--output", type=Path, default=Path.home() / ".local/state/cow-agent",
                        help="parent of batch directories on the repository's CoW volume")


def parse_args():
    parser = argparse.ArgumentParser(
        prog="cow-agent",
        description="Run a command in CoW clones of HEAD plus local dependency/build caches. "
                    "AGENT_INDEX starts at 1. Patches go to ~/.local/state/cow-agent/.",
        epilog="Example: cow-agent -n 100 -j 8 -- sh -c 'echo $AGENT_INDEX > result.txt'. "
               "Commands: history, status, audit, recover, resume, gc, storage, snapshot, restore, "
               "conflicts, dashboard, remote, mcp. Use COMMAND --help for details.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {version()}")
    parser.add_argument("-n", "--count", type=int, default=1, help="total agents (default 1)")
    parser.add_argument("-j", "--jobs", type=int, default=8, help="concurrent agents (default 8)")
    output_argument(parser)
    parser.add_argument("--install", action="store_true", help="prepare pnpm/uv lockfiles once per batch")
    parser.add_argument("--policy", type=Path, help="trusted host execution policy JSON")
    parser.add_argument("--timeout", type=float, default=0, help="seconds per command, zero disables")
    parser.add_argument("--retries", type=int, default=0, help="additional attempts on fresh clones")
    parser.add_argument("--min-free-mib", type=int, default=1024, help="pause admission below this free space")
    parser.add_argument("--disk-budget-mib", type=int, default=0, help="pause on this volume free-space drop")
    parser.add_argument("--memory-per-job-mib", type=int, default=512, help="adaptive RAM estimate per job")
    parser.add_argument("--fixed-jobs", action="store_false", dest="adaptive", help="disable CPU/RAM adaptation")
    parser.add_argument("--retention-days", type=int, help="collect verified old workspaces on startup")
    parser.add_argument("--resume", type=Path, metavar="BATCH")
    parser.add_argument("--mcp-worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--expected-base", help=argparse.SUPPRESS)
    parser.add_argument("--index-offset", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--total-count", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- command [arguments...]")
    argv = sys.argv[1:]
    if argv[:1] == ["resume"]:
        argv[0] = "--resume"
    defaults = {name: parser.get_default(name) for name in (
        "timeout", "retries", "min_free_mib", "disk_budget_mib", "memory_per_job_mib", "adaptive", "jobs"
    )}
    parser.set_defaults(**dict.fromkeys(defaults))
    args = parser.parse_args(argv)
    if not args.resume:
        for name, default in defaults.items():
            if getattr(args, name) is None:
                setattr(args, name, default)
    if args.command[:1] == ["--"]:
        args.command.pop(0)
    if not args.command or args.count < 1 or (args.jobs is not None and args.jobs < 1):
        parser.error("provide a command and positive count and jobs")
    if sys.platform not in ("darwin", "linux"):
        parser.error("cow-agent needs APFS or a Linux reflink filesystem")
    if not math.isfinite(args.timeout or 0) or min(args.timeout or 0, args.min_free_mib or 0,
                                                  args.disk_budget_mib or 0, args.index_offset, args.total_count) < 0:
        parser.error("resource limits and offsets must be finite and nonnegative")
    if not 0 <= (args.retries or 0) <= 10 or (args.memory_per_job_mib is not None and args.memory_per_job_mib < 1):
        parser.error("use 0–10 retries and a positive per-job memory estimate")
    if args.retention_days is not None and args.retention_days < 1:
        parser.error("retention must be at least one day")
    if args.index_offset + args.count > (args.total_count or args.count):
        parser.error("invalid global task range")
    args.policy = args.policy.expanduser().absolute() if args.policy else None
    default = Path.home() / ".config/cow-agent/policy.json"
    if args.policy is None and default.exists():
        args.policy = default
    return args


def repository(path, output):
    for key in git(path, "rev-parse", "--local-env-vars").decode().splitlines():
        os.environ.pop(key, None)
    source = git_path(path, "--show-toplevel")
    state = output.expanduser().resolve()
    if state.is_relative_to(source):
        raise ValueError("Choose --output outside the source repository")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state.stat().st_dev != source.stat().st_dev:
        raise ValueError("Choose --output on the same CoW volume as the repository")
    return source, state


def serve_mcp():
    parser = argparse.ArgumentParser(prog="cow-agent mcp", description="Serve cow-agent tools over stdio.")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Git repository (default: current)")
    output_argument(parser)
    parser.add_argument("--policy", type=Path)
    args = parser.parse_args(sys.argv[2:])
    if sys.platform not in ("darwin", "linux") or sys.version_info < (3, 11):
        parser.error("MCP requires macOS or Linux and Python 3.11 or later")
    try:
        from cow_agent.server import serve
    except ModuleNotFoundError as error:
        if error.name != "mcp":
            raise
        parser.error("Install cow-agent-cli with the [mcp] extra. See the MCP section in the README.")
    repo, output = repository(args.repo.expanduser(), args.output)
    policy_path = args.policy.expanduser().absolute() if args.policy else None
    default = Path.home() / ".config/cow-agent/policy.json"
    if policy_path is None and default.exists():
        policy_path = default
    serve(repo, output, policy_path)
    return 0


def main():
    try:
        if sys.argv[1:2] == ["mcp"]:
            return serve_mcp()
        cmd = sys.argv[1] if len(sys.argv) > 1 else ""
        if cmd == "remote":
            from cow_agent import remote
            return remote.main(sys.argv[2:])
        if cmd == "dashboard":
            from cow_agent import dashboard
            return dashboard.main(sys.argv[2:])
        if cmd in ("conflicts", "restore", "snapshot"):
            from cow_agent import patches
            return patches.main(sys.argv[1:])
        if cmd in ("history", "status", "audit", "recover", "gc", "storage"):
            from cow_agent import maintenance
            return maintenance.main(sys.argv[1:])
        args = parse_args()
        source, state = repository(".", args.resume.parent if args.resume else args.output)
        return runner.run(args, source, state)
    except BlockingIOError:
        print("cow-agent: Batch is locked by a running supervisor or worker", file=sys.stderr)
        return 1
    except (OSError, subprocess.SubprocessError, ValueError, sqlite3.Error) as error:
        print(f"cow-agent: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
