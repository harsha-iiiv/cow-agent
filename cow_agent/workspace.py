"""Prepare local CoW workspaces and replay final patches in trusted Git metadata."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from cow_agent.history import digest, regular
from cow_agent.storage import clone


CACHES = ("node_modules", ".venv", "target", ".next", ".turbo", ".vite", ".cache")


def git(root, *args, stdout=subprocess.PIPE, **options):
    # Only consult the caller's repository-local configuration. A global filter
    # selected by a job's .gitattributes must never execute during patch export.
    env = dict(options.pop("env", os.environ), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", root, *args], check=True,
        stdout=stdout, env=env, **options,
    ).stdout


def git_path(root, *args):
    return Path(os.fsdecode(git(root, "rev-parse", *args).rstrip(b"\n")))


def init_repo(source, seed, base):
    # Private refs, index and writable object store. The original repo supplies history.
    if os.path.lexists(seed) and (seed.is_symlink() or any(seed.iterdir())):
        raise ValueError("Destination must be new or empty")
    objects = git_path(source, "--path-format=absolute", "--git-path", "objects")
    fmt = git(source, "rev-parse", "--show-object-format").decode().strip()
    git(source, "init", "-q", "--template=", "-b", "agent", "--object-format=" + fmt, seed)
    meta = seed / ".git"
    if b"\n" in bytes(objects):
        raise ValueError("Git object path contains a newline")
    (meta / "objects/info/alternates").write_bytes(bytes(objects) + b"\n")
    (meta / "info").mkdir(exist_ok=True)
    (meta / "info/exclude").write_text("".join(name + "/\n" for name in CACHES) + "/.cow-usage.json\n")
    git(seed, "update-ref", "HEAD", base)
    git(seed, "read-tree", base)


def prepare(source, seed, base, install=False, *, caches=True, setup=None):
    init_repo(source, seed, base)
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

    envs = prepare_caches(source, seed, parents, install, setup) if caches else []
    if install:
        # Install scripts had write access to the seed, including .git/config.
        # Replace metadata from a trusted repo before invoking Git again.
        if seed.resolve() != seed or not seed.is_dir():
            raise ValueError("Installer replaced the seed")
        with tempfile.TemporaryDirectory(dir=seed.parent) as directory:
            trusted = Path(directory) / "trusted"
            init_repo(source, trusted, base)
            (seed / ".git").rename(Path(directory) / "discard")
            (trusted / ".git").rename(seed / ".git")
    if git(seed, "rev-parse", "HEAD").decode().strip() != base or git(
        seed, "status", "--porcelain", "--untracked-files=normal"
    ):
        raise ValueError("Prepared seed differs from HEAD. Check filters, lockfiles or build outputs.")
    return envs


def prepare_caches(source, seed, parents, install, setup):
    envs = []
    for parent in parents:
        for name in CACHES:
            rel = parent / name
            src = source / rel
            if not src.is_dir() or src.resolve() != src or os.path.lexists(seed / rel):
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
            setup(seed, ["pnpm", "install", "--frozen-lockfile", "--config.package-import-method=clone"])
        if (seed / "uv.lock").exists():
            setup(seed, ["uv", "sync", "--frozen", "--link-mode", "clone"])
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


def replay(repo, base, patch):
    git(repo, "read-tree", base)
    if not patch.is_file() or patch.is_symlink():
        raise ValueError("Expected a regular patch")
    if patch.stat().st_size:
        git(repo, "apply", "--cached", "--whitespace=nowarn", patch)
    return git(repo, "write-tree").decode().strip()


def verify(source, base, patch, expected_digest=None):
    with tempfile.TemporaryDirectory(dir=patch.parent, prefix=".verify-") as directory:
        repo = Path(directory)
        init_repo(source, repo, base)
        if expected_digest is not None:
            # Pin the bytes across hashing and replay without duplicating a large patch.
            if not patch.is_file() or patch.is_symlink():
                raise ValueError(f"Expected a regular patch at {patch}")
            saved = repo / "result.patch"
            clone(patch, saved)
            with regular(saved) as stream:
                if digest(stream) != expected_digest:
                    raise ValueError(f"{patch} differs from its recorded patch digest")
            patch = saved
        return replay(repo, base, patch)


def export(work, base, patch, source):
    """Build a snapshot without executing the agent's Git config, helpers or hooks."""
    index = work / ".git/index"
    if index.resolve() != index or not index.is_file():
        raise ValueError("Missing or unsafe agent index")
    with tempfile.TemporaryDirectory(dir=patch.parent, prefix=".export-") as directory:
        repo = Path(directory)
        init_repo(source, repo, base)
        env = dict(os.environ, GIT_DIR=str(repo / ".git"), GIT_WORK_TREE=str(work))
        # Include force-added files even when newly ignored. Read a private index copy.
        copied = repo / "agent-index"
        clone(index, copied)
        ignored = git(work, "ls-files", "--cached", "--ignored", "--exclude-standard", "-z",
                      env=dict(env, GIT_INDEX_FILE=str(copied)))
        git(work, "add", "-A", env=env)
        paths = [name for name in ignored.split(b"\0") if name and os.path.lexists(work / os.fsdecode(name))]
        if paths:
            git(work, "--literal-pathspecs", "add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul",
                input=b"\0".join(paths) + b"\0", env=env)
        if git(work, "diff", "--ignore-submodules=none", "--name-only", env=env):
            raise ValueError("Uncaptured changes after staging")
        raw = git(repo, "diff", "--cached", "--raw", "--ignore-submodules=none",
                  "--no-renames", "-z", base, "--")
        if any(b"160000" in row.lstrip(b":").split()[:2] for row in raw.split(b"\0")[::2]):
            raise ValueError("Nested repository changes require manual recovery")
        expected = git(repo, "write-tree").decode().strip()
        pending = repo / "result.patch"
        with pending.open("xb") as stream:
            git(repo, "diff", "--cached", "--binary", "--full-index", "--no-ext-diff",
                "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", "--ignore-submodules=none",
                base, "--", stdout=stream)
            stream.flush()
            os.fsync(stream.fileno())
        if replay(repo, base, pending) != expected:
            raise ValueError("Patch replay did not reproduce the final tree")
        # Atomic no-replace publication, including during crash recovery.
        os.link(pending, patch)
        return expected
