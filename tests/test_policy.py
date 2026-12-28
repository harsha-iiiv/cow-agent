import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cow_agent.policy import INSTALLERS, Policy, load_policy


class PolicyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "source"
        self.work = self.root / 'work (test) "quoted"'
        self.file = self.root / "rules.json"
        for directory in (self.source, self.work):
            subprocess.run(["git", "init", "-q", directory], check=True)

    def configure(self, commands, **options):
        rule = dict(commands=commands, **options)
        self.file.write_text(json.dumps({"repositories": {str(self.source): rule}}))
        return load_policy(self.source, self.file)

    def test_local_workflow_and_exact_authorization(self):
        argv = ["sh", "-c", "echo ok > main"]
        with patch.object(Path, "home", return_value=self.root):
            policy = load_policy(self.source)
            self.assertEqual(policy.launch(self.work, argv, {"PRIVATE": "v"}), (argv, {"PRIVATE": "v"}))
            self.configure([argv])
            default = self.root / ".config/cow-agent/policy.json"
            default.parent.mkdir(parents=True)
            self.file.rename(default)
            policy = load_policy(self.source)
            self.assertTrue(policy.enabled)
            policy.authorize(argv)
            with self.assertRaises(ValueError):
                policy.authorize(argv + ["another"])
            with self.assertRaises(ValueError):
                policy.authorize(argv, mcp=True)
            with self.assertRaises(ValueError):
                policy.authorize(argv, install=True)
            with self.assertRaises(ValueError):
                policy.launch(self.work, list(INSTALLERS[0]), {})
            with self.assertRaises(ValueError):
                load_policy(self.work)
            policy = self.configure([argv], allow_install=True, allow_mcp=True)
            policy.authorize(argv, mcp=True, install=True)

    def test_reject_invalid_or_untrusted_configuration(self):
        with self.assertRaises(ValueError):
            load_policy(self.source, self.file)
        for opts in ({"unexpected": True}, {"allow_mcp": "false"}, {"network": False},
                     {"env": ["BAD=VALUE"]}, {"cpu_seconds": True}, {"memory_mb": 0},
                     {"read_only": ["relative"]}):
            with self.subTest(options=opts), self.assertRaises(ValueError):
                self.configure([["true"]], **opts)
        self.file.write_text('{"repositories": {}, "repositories": {}}')
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            load_policy(self.source, self.file)
        self.configure([["true"]])
        self.file.chmod(0o666)
        with self.assertRaises(ValueError):
            load_policy(self.source, self.file)
        self.file.chmod(0o600)
        inside = self.source / "rules.json"
        self.file.rename(inside)
        with self.assertRaises(ValueError):
            load_policy(self.source, inside)
        self.file.symlink_to(inside)
        with self.assertRaises(ValueError):
            load_policy(self.source, self.file)

    def test_missing_backend_fails_closed(self):
        policy = self.configure([["true"]])
        with patch("cow_agent.policy.os.access", return_value=False), self.assertRaises(ValueError):
            policy.launch(self.work, ["true"], {})

    def test_memory_accounting(self):
        policy = Policy(enabled=True, memory_mb=2)
        sample = subprocess.CompletedProcess([], 0, stdout="1 1025\n1 1024\n2 16\n")
        with patch("cow_agent.policy.subprocess.run", return_value=sample):
            self.assertTrue(policy.memory_exceeded(1))
            self.assertFalse(policy.memory_exceeded(2))
        with patch("cow_agent.policy.subprocess.run", side_effect=OSError), self.assertRaises(ValueError):
            policy.memory_exceeded(1)

    def require_sandbox(self):
        if sys.platform == "linux":
            if not Path("/usr/bin/bwrap").exists():
                self.skipTest("requires bubblewrap")
            result = subprocess.run(
                ["/usr/bin/bwrap", "--unshare-all", "--ro-bind", "/", "/", "--", "/bin/true"],
                capture_output=True,
            )
            if result.returncode:
                self.skipTest("kernel restricts user namespaces")

    def test_cli_policy_enforcement(self):
        self.require_sandbox()
        (self.source / "tracked").write_text("original\n")
        git = ["git", "-C", self.source, "-c", "core.hooksPath=/dev/null",
               "-c", "user.name=Test", "-c", "user.email=test@example.org"]
        subprocess.run([*git, "add", "tracked"], check=True)
        subprocess.run([*git, "commit", "-qm", "base"], check=True)
        command = [
            "sh", "-ec",
            'test -z "$PRIVATE" && test "$ALLOWED" = yes && git show HEAD:tracked > result && echo "$AGENT_INDEX" >> result',
        ]
        self.configure([command], env=["ALLOWED"], cpu_seconds=30, memory_mb=256)
        output = self.root / "output"
        launcher = (Path(__file__).resolve().parents[1] / "cow-agent")

        def run(*args):
            return subprocess.run(
                [sys.executable, launcher, "--policy", self.file, "--output", output, "--", *args],
                cwd=self.source, env=dict(os.environ, ALLOWED="yes", PRIVATE="hidden"),
                capture_output=True, text=True, timeout=20,
            )

        denied = run("sh", "-ec", "echo rejected > tracked")
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("allowlist", denied.stderr)
        allowed = run(*command)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        patch_file, = output.glob("batch-*/1.patch")
        self.assertIn("+original\n+1\n", patch_file.read_text())
        self.assertEqual((self.source / "tracked").read_text(), "original\n")

    def test_real_sandbox_permissions_and_limits(self):
        self.require_sandbox()
        (self.root / "outside").write_text("private")
        (self.work / "escape").symlink_to(self.root / "outside")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            script = """
import os, pathlib, resource, socket, sys
assert resource.getrlimit(resource.RLIMIT_CPU) == (20, 20)
assert os.environ["APPROVED"] == "allowed" and "PRIVATE" not in os.environ
assert os.environ["AGENT_INDEX"] == "3" and os.environ["COW_USAGE_FILE"] == "report"
assert pathlib.Path.home() == pathlib.Path.cwd() / ".git/cow-agent-home"
assert socket.socket().connect_ex(("127.0.0.1", int(sys.argv[1]))) != 0
for path in ("escape", "../outside"):
    for mode in ("r", "w"):
        try:
            open(path, mode).close()
        except OSError:
            continue
        raise AssertionError((path, mode))
pathlib.Path("inside").write_text("ok")
"""
            command = [str(Path(sys.executable).resolve()), "-I", "-c", script, str(listener.getsockname()[1])]
            policy = self.configure([command], env=["APPROVED"], cpu_seconds=20, memory_mb=512,
                                    read_only=[sys.base_prefix])
            env = dict(APPROVED="allowed", PRIVATE="hidden", AGENT_INDEX="3", COW_USAGE_FILE="report")
            argv, clean = policy.launch(self.work, command, env)
            result = subprocess.run(argv, cwd=self.work, env=clean, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "outside").read_text(), "private")
        self.assertEqual((self.work / "inside").read_text(), "ok")


if __name__ == "__main__":
    unittest.main()
