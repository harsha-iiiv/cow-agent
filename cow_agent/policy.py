"""Host-owned execution policy for agent commands and dependency preparation."""

import json
import os
import re
import resource
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


SYSTEM_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
INSTALLERS = (
    ("pnpm", "install", "--frozen-lockfile", "--config.package-import-method=clone"),
    ("uv", "sync", "--frozen", "--link-mode", "clone"),
)
ALLOWED_KEYS = {
    "commands", "allow_install", "allow_mcp", "env", "network", "read_only",
    "cpu_seconds", "memory_mb",
}


def _mac_sandbox(work, readable, network):
    executable = "/usr/bin/sandbox-exec"
    if not os.access(executable, os.X_OK):
        raise ValueError("This policy requires macOS sandbox-exec")
    # Pass paths as data, including paths with quotes and parentheses.
    params = ["-D", f"WORK={work}"]
    profile = [
        "(version 1)", "(deny default)", '(import "system.sb")',
        "(allow process-exec process-fork sysctl-read file-read-metadata)",
        "(allow signal (target self))",
        '(allow file-read* file-write* file-map-executable (subpath (param "WORK")))',
        '(allow file-read* (subpath "/private/var/select"))',
        # uv reads system proxy settings even when installing offline.
        '(allow mach-lookup (global-name "com.apple.SystemConfiguration.configd"))',
        "(system-network) (allow network*)" if network else "(deny network*)",
    ]
    tools = ("/Applications/Xcode.app/Contents", "/Library/Developer/CommandLineTools")
    prefixes = ("/opt/homebrew", "/usr/local")
    packages = [f"{base}/{sub}" for base in prefixes for sub in ("bin", "lib", "Cellar", "opt", "share")]
    for i, path in enumerate([*tools, *packages, *readable]):
        params.extend(["-D", f"READ_{i}={path}"])
        profile.append(f'(allow file-read* file-map-executable (subpath (param "READ_{i}")))')
    return [executable, *params, "-p", "\n".join(profile)]


def _linux_sandbox(work, readable, network):
    executable = "/usr/bin/bwrap"
    if not os.access(executable, os.X_OK):
        raise ValueError("This policy requires bubblewrap at /usr/bin/bwrap")
    args = [executable, "--die-with-parent", "--unshare-all", "--proc", "/proc", "--dev", "/dev"]
    if network:
        args.append("--share-net")
    system = ["/usr", "/bin", "/lib", "/lib64", "/sbin", "/etc/ld.so.cache", "/etc/ssl"]
    if network:
        system += ["/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf"]
    for path in system:
        if os.path.islink(path) and path in ("/bin", "/sbin", "/lib", "/lib64"):
            args.extend(["--symlink", os.readlink(path), path])
        elif os.path.exists(path):
            args.extend(["--ro-bind", path, path])
    for path in readable:
        args.extend(["--ro-bind", str(path), str(path)])
    return [*args, "--bind", str(work), str(work), "--remount-ro", "/", "--chdir", str(work), "--"]


@dataclass(frozen=True)
class Policy:
    enabled: bool = False
    commands: tuple = ()
    allow_install: bool = False
    allow_mcp: bool = False
    env: tuple = ()
    network: bool = False
    read_only: tuple = ()
    cpu_seconds: int = 0
    memory_mb: int = 0

    def authorize(self, command, *, install=False, mcp=False):
        if not self.enabled:
            return
        if mcp and not self.allow_mcp:
            raise ValueError("Repository policy denies MCP launches")
        if install and not self.allow_install:
            raise ValueError("Repository policy denies dependency installation")
        if tuple(command) not in self.commands:
            raise ValueError("Command and arguments are absent from the repository allowlist")

    def launch(self, work: Path, argv: list[str], env: dict):
        if not self.enabled:
            return argv, env
        if not (self.allow_install and tuple(argv) in INSTALLERS):
            self.authorize(argv)
        work = work.resolve(strict=True)
        if sys.platform == "darwin":
            sandbox = _mac_sandbox(work, self.read_only, self.network)
        elif sys.platform == "linux":
            sandbox = _linux_sandbox(work, self.read_only, self.network)
        else:
            raise ValueError("No supported sandbox on this platform")

        sandbox_home = work / ".git/cow-agent-home"
        if sandbox_home.resolve() != sandbox_home or not (work / ".git").is_dir():
            raise ValueError("Unsafe sandbox home directory")
        sandbox_home.mkdir(mode=0o700, exist_ok=True)
        names = ("AGENT_INDEX", "AGENT_COUNT", "AGENT_ATTEMPT", "COW_USAGE_FILE", *self.env)
        clean = {key: env[key] for key in names if key in env}
        clean.update(HOME=str(sandbox_home), TMPDIR=str(sandbox_home), PWD=str(work), PATH=SYSTEM_PATH,
                     LANG="en_US.UTF-8", GIT_CONFIG_NOSYSTEM="1", UV_LINK_MODE="clone",
                     npm_config_package_import_method="clone")
        if (work / ".venv/bin/python").exists():
            clean["VIRTUAL_ENV"] = str(work / ".venv")
            clean["PATH"] = str(work / ".venv/bin") + os.pathsep + SYSTEM_PATH

        # Resolve the approved executable independently of the agent's PATH.
        command = list(argv)
        if "/" not in command[0]:
            executable = shutil.which(command[0], path=SYSTEM_PATH)
            if not executable:
                raise ValueError("Approved executable unavailable on the policy system path")
            command[0] = executable
        if self.cpu_seconds or (self.memory_mb and sys.platform == "linux"):
            # Resource setup happens in an isolated child. preexec_fn is unsafe
            # with the runner's thread pool.
            sandbox = [sys.executable, "-I", "-S", __file__, str(self.cpu_seconds),
                       str(self.memory_mb), *sandbox]
        return [*sandbox, *command], clean

    def memory_exceeded(self, pgid: int) -> bool:
        """Sample the process group's combined resident memory, including children."""
        if not self.memory_mb:
            return False
        try:
            result = subprocess.run(
                ["/bin/ps", "-axo", "pgid=,rss="], text=True, capture_output=True,
                check=True, timeout=3, env={"LC_ALL": "C"},
            )
            rows = (row.split() for row in result.stdout.splitlines() if row.strip())
            used_kib = sum(int(rss) for group, rss in rows if int(group) == pgid)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise ValueError("Unable to enforce resident memory limit") from error
        return used_kib > self.memory_mb * 1024


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate JSON policy key")
        result[key] = value
    return result


def _read_policy(path):
    def opener(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, encoding="utf-8", opener=opener) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022:
            raise ValueError("Policy must be a user/root-owned regular file without group or other writes")
        return json.load(stream, object_pairs_hook=_unique)


def load_policy(source: Path, path: Optional[Path] = None) -> Policy:
    """An absent default policy preserves the original trusted-local workflow."""
    source = source.resolve(strict=True)
    default = path is None
    path = Path.home() / ".config/cow-agent/policy.json" if default else Path(path).expanduser()
    try:
        document = _read_policy(path)
    except FileNotFoundError:
        if default:
            return Policy()
        raise ValueError("Requested policy file does not exist") from None
    except OSError as error:
        raise ValueError("Failed to read trusted policy file") from error
    if path.resolve().is_relative_to(source):
        raise ValueError("Policy must be stored outside the repository")
    if not isinstance(document, dict) or set(document) != {"repositories"}:
        raise ValueError("The policy requires a repositories object")
    repos = document["repositories"]
    if not isinstance(repos, dict) or str(source) not in repos:
        raise ValueError("Repository is absent from the policy")
    rule = repos[str(source)]
    if not isinstance(rule, dict) or set(rule) - ALLOWED_KEYS:
        raise ValueError("Invalid repository rule or unknown policy option")
    commands = rule.get("commands")
    if not isinstance(commands, list) or not commands:
        raise ValueError("Policy requires a nonempty list of approved commands")
    for command in commands:
        if (not isinstance(command, list) or not command
                or not all(isinstance(arg, str) and "\0" not in arg for arg in command)
                or not command[0].strip()):
            raise ValueError("Each policy command must be an argv array")
    for key in ("allow_mcp", "allow_install"):
        if type(rule.get(key, False)) is not bool:
            raise ValueError(f"{key} must be a boolean")
    for key in ("cpu_seconds", "memory_mb"):
        value = rule.get(key, 1)
        if type(value) is not int or value <= 0:
            raise ValueError(f"{key} must be a positive integer")
    if rule.get("network", "deny") not in ("allow", "deny"):
        raise ValueError("network must be allow or deny")
    env = rule.get("env", [])
    if not isinstance(env, list) or not all(
        isinstance(name, str) and re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", name) for name in env
    ):
        raise ValueError("env must be a list of environment variable names")
    readable = rule.get("read_only", [])
    if not isinstance(readable, list) or not all(isinstance(p, str) and Path(p).is_absolute() for p in readable):
        raise ValueError("read_only requires absolute paths")
    paths = [Path(p).resolve(strict=True) for p in readable]
    objects = subprocess.check_output(
        ["git", "-C", source, "rev-parse", "--path-format=absolute", "--git-path", "objects"]
    )
    paths.append(Path(os.fsdecode(objects.rstrip(b"\n"))).resolve(strict=True))
    return Policy(
        enabled=True, commands=tuple(map(tuple, commands)), allow_install=rule.get("allow_install", False),
        allow_mcp=rule.get("allow_mcp", False), env=tuple(env), network=rule.get("network") == "allow",
        read_only=tuple(paths), cpu_seconds=rule.get("cpu_seconds", 0), memory_mb=rule.get("memory_mb", 0),
    )


if __name__ == "__main__":
    cpu, memory = map(int, sys.argv[1:3])
    if cpu:
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
    if memory and sys.platform == "linux":
        resource.setrlimit(resource.RLIMIT_AS, (memory << 20, memory << 20))
    os.execv(sys.argv[3], sys.argv[3:])
