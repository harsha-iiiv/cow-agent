"""Run commands in private APFS clones of a Git revision and export their patches."""

import argparse
import ctypes
import importlib.metadata
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path


CACHES = ("node_modules", ".venv", "target", ".next", ".turbo", ".vite", ".cache")
STOP = threading.Event()
if sys.platform == "darwin":
    clonefile = ctypes.CDLL(None, use_errno=True).clonefile
    clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
    clonefile.restype = ctypes.c_int


def clone(source, destination):
    # CLONE_NOFOLLOW preserves a symlink as a symlink. Never fall back to a full copy.
    if clonefile(bytes(source), bytes(destination), 1):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(source), None, str(destination))


def git(root, *args, stdout=subprocess.PIPE, **options):
    return subprocess.run(
        ["git", "-C", root, *args], check=True, stdout=stdout, **options,
    ).stdout


def git_path(root, *args):
    return Path(os.fsdecode(git(root, "rev-parse", *args).rstrip(b"\n")))


def prepare(source, seed, base, install):
    # Private refs, index and writable object store. The original repo supplies history.
    objects = git_path(source, "--path-format=absolute", "--git-path", "objects")
    fmt = git(source, "rev-parse", "--show-object-format").decode().strip()
    git(source, "init", "-q", "--template=", "-b", "agent", "--object-format=" + fmt, seed)
    meta = seed / ".git"
    (meta / "objects/info/alternates").write_bytes(bytes(objects) + b"\n")
    (meta / "info").mkdir(exist_ok=True)
    (meta / "info/exclude").write_text("".join(name + "/\n" for name in CACHES))
    git(seed, "update-ref", "HEAD", base)
    git(seed, "read-tree", base)

    # Only reuse bytes matching HEAD. Materialize locally edited or missing files from Git.
    changed = set(git(source, "diff", "--name-only", "--no-renames", "-z", base, "--").split(b"\0"))
    parents = {Path(".")}
    missing = []
    for entry in git(seed, "ls-files", "--stage", "-z").split(b"\0")[:-1]:
        mode, name = entry.split(b"\t", 1)
        rel = Path(os.fsdecode(name))
        parents.update(rel.parents)
        src = source / rel
        dest = seed / rel
        if mode.startswith(b"160000 "):
            dest.mkdir(parents=True, exist_ok=True)
            print(f"Submodule {rel} left uninitialized", file=sys.stderr)
        elif name in changed or not os.path.lexists(src):
            missing.append(name)
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            clone(src, dest)
    if missing:
        git(seed, "checkout-index", "-z", "--stdin", input=b"\0".join(missing) + b"\0")

    envs = prepare_caches(source, seed, parents, install)
    if git(seed, "rev-parse", "HEAD").decode().strip() != base or git(
        seed, "status", "--porcelain", "--untracked-files=normal"
    ):
        raise ValueError("Prepared seed differs from HEAD. Check filters, lockfiles or build outputs.")
    return envs


def prepare_caches(source, seed, parents, install):
    envs = []
    for parent in parents:
        for name in CACHES:
            rel = parent / name
            src = source / rel
            if not src.is_dir() or src.is_symlink() or os.path.lexists(seed / rel):
                continue
            if name == "target" and not (src.parent / "Cargo.toml").is_file():
                continue
            if install and rel == Path(".venv") and (seed / "uv.lock").is_file():
                continue
            clone(src, seed / rel)
            if name == ".venv":
                envs.append(rel)
    if install:
        if (seed / "pnpm-lock.yaml").exists():
            subprocess.run(["pnpm", "install", "--frozen-lockfile", "--config.package-import-method=clone"],
                           cwd=seed, check=True, env=agent_environment(seed))
        if (seed / "uv.lock").exists():
            subprocess.run(["uv", "sync", "--frozen", "--link-mode", "clone"],
                           cwd=seed, check=True, env=agent_environment(seed))
            envs.append(Path(".venv"))
    return envs


def relocate_venv(venv, old_roots, work):
    # Entry points, activation scripts and editable installs can embed the old path.
    scripts = venv / "bin"
    if not scripts.is_dir() or scripts.is_symlink():
        return
    files = list(scripts.iterdir()) + list(venv.glob("lib/python*/site-packages/*.pth"))
    for path in files:
        if not path.is_file() or path.stat().st_size > 1024 * 1024 or path.resolve() != path:
            continue
        data = path.read_bytes()
        if b"\0" in data:
            continue
        updated = data
        for root in old_roots:
            updated = updated.replace(bytes(root) + b"/", bytes(work) + b"/")
        if updated != data:
            path.write_bytes(updated)


def export(work, base, patch):
    # Keep the original index recoverable if extraction or validation fails.
    index = patch.with_suffix(".index")
    env = dict(os.environ, GIT_INDEX_FILE=str(index))
    clone(work / ".git/index", index)
    git(work, "add", "-A", env=env)
    if git(work, "diff", "--ignore-submodules=none", "--name-only", env=env):
        raise ValueError("Uncaptured changes after staging")
    # A patch records a gitlink's commit ID but cannot carry its nested repository.
    raw = git(work, "diff", "--cached", "--raw", "--ignore-submodules=none",
              "--no-renames", "-z", base, "--", env=env)
    if any(b"160000" in header.lstrip(b":").split()[:2] for header in raw.split(b"\0")[::2]):
        raise ValueError("Nested repository changes require manual recovery")
    expected = git(work, "write-tree", env=env)
    pending = patch.with_suffix(".partial")
    with pending.open("xb") as stream:
        git(work, "diff", "--cached", "--binary", "--full-index", "--no-ext-diff",
            "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", "--ignore-submodules=none",
            base, "--", stdout=stream, env=env)
        stream.flush()
        os.fsync(stream.fileno())
    # Confirm the patch reproduces the exact tree, including binary and mode changes.
    git(work, "read-tree", base, env=env)
    if pending.stat().st_size:
        git(work, "apply", "--cached", "--whitespace=nowarn", pending, env=env)
    if git(work, "write-tree", env=env) != expected:
        raise ValueError("Patch replay did not reproduce the final tree")
    pending.rename(patch)
    index.unlink()


def agent_environment(work):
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


def execute(work, command, number, count):
    if STOP.is_set():
        return 130
    env = agent_environment(work)
    env.update(AGENT_INDEX=str(number), AGENT_COUNT=str(count))
    with subprocess.Popen(command, cwd=work, env=env, start_new_session=True,
                          stdin=subprocess.DEVNULL if count > 1 else None) as proc:
        while proc.poll() is None:
            if STOP.wait(0.1):
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                return 130
        return proc.returncode


def version():
    try:
        return importlib.metadata.version("cow-agent")
    except importlib.metadata.PackageNotFoundError:
        return "source checkout"


def output_argument(parser):
    parser.add_argument("--output", type=Path, default=Path.home() / ".local/state/cow-agent",
                        help="parent of batch directories on the repository's APFS volume")


def parse_args():
    parser = argparse.ArgumentParser(
        prog="cow-agent",
        description="Run a command in APFS clones of HEAD plus local dependency/build caches. "
                    "AGENT_INDEX starts at 1. Patches go to ~/.local/state/cow-agent/.",
        epilog="Example: cow-agent -n 100 -j 8 -- sh -c 'echo $AGENT_INDEX > result.txt'. "
               "Use 'cow-agent mcp --help' to configure the optional stdio server.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {version()}")
    parser.add_argument("-n", "--count", type=int, default=1, help="total agents (default 1)")
    parser.add_argument("-j", "--jobs", type=int, default=8, help="concurrent agents (default 8)")
    output_argument(parser)
    parser.add_argument("--install", action="store_true", help="prepare pnpm/uv lockfiles once per batch")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- command [arguments...]")
    args = parser.parse_args()
    if args.command[:1] == ["--"]:
        args.command.pop(0)
    if not args.command or min(args.count, args.jobs) < 1:
        parser.error("provide a command and positive count and jobs")
    if sys.platform != "darwin":
        parser.error("cow-agent requires macOS and an APFS volume")
    return args


def run_agent(number, args, source, seed, base, envs):
    if STOP.is_set():
        return 130
    work = seed.parent / f"work-{number}"
    patch = seed.parent / f"{number}.patch"
    try:
        clone(seed, work)
        for rel in envs:
            relocate_venv(work / rel, (source, seed), work)
    except OSError as error:
        print(f"[{number}] Workspace setup failed: {error}", file=sys.stderr)
        if work.is_dir() and not isinstance(error, FileExistsError):
            shutil.rmtree(work)
        return 1

    try:
        result = execute(work, args.command, number, args.count)
    except OSError as error:
        print(f"[{number}] {error}", file=sys.stderr)
        result = 1
    try:
        export(work, base, patch)
        shutil.rmtree(work)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        print(f"[{number}] {exc}. Inspect {work}", file=sys.stderr)
        return 1
    print(f"[{number}] exit {result}  {patch}", file=sys.stderr, flush=True)
    return result


def repository(path, output):
    for key in git(path, "rev-parse", "--local-env-vars").decode().splitlines():
        os.environ.pop(key, None)
    source = git_path(path, "--show-toplevel")
    state = output.expanduser().resolve()
    if state.is_relative_to(source):
        raise ValueError("Choose --output outside the source repository")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state.stat().st_dev != source.stat().st_dev:
        raise ValueError("Choose --output on the same APFS volume as the repository")
    return source, state


def run_batch(args):
    source, state = repository(".", args.output)
    base = git(source, "rev-parse", "--verify", "HEAD").decode().strip()
    batch = Path(tempfile.mkdtemp(prefix="batch-", dir=state))
    (batch / "base").write_text(base + "\n")
    print(f"Base {base}\nPatches {batch}", file=sys.stderr, flush=True)
    seed = batch / "seed"
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: STOP.set())

    try:
        envs = prepare(source, seed, base, args.install)

        def run(number):
            return run_agent(number, args, source, seed, base, envs)

        with ThreadPoolExecutor(max_workers=min(args.jobs, args.count)) as pool:
            statuses = list(pool.map(run, range(1, args.count + 1)))
        if STOP.is_set():
            return 130
        return next((code if code > 0 else 128 - code for code in statuses if code), 0)
    finally:
        if seed.exists():
            shutil.rmtree(seed)


def serve_mcp():
    parser = argparse.ArgumentParser(prog="cow-agent mcp", description="Serve cow-agent tools over stdio.")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Git repository (default: current)")
    output_argument(parser)
    args = parser.parse_args(sys.argv[2:])
    if sys.platform != "darwin" or sys.version_info < (3, 11):
        parser.error("MCP requires macOS and Python 3.11 or later")
    try:
        from cow_agent.server import serve
    except ModuleNotFoundError as error:
        if error.name != "mcp":
            raise
        parser.error("Install cow-agent with the [mcp] extra. See the MCP section in the README.")
    serve(*repository(args.repo.expanduser(), args.output))
    return 0


def main():
    try:
        if sys.argv[1:2] == ["mcp"]:
            return serve_mcp()
        return run_batch(parse_args())
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        print(f"cow-agent: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
