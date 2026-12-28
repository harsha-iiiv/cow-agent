"""Exercise the SSH protocol with local worker processes and a stand-in transport."""

import asyncio
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from cow_agent import history, remote


ROOT = Path(__file__).resolve().parents[1]
TASK = ["sh", "-c", 'echo "$AGENT_INDEX/$AGENT_COUNT" > result']


class RemoteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "sample repo"
        self.repo.mkdir()
        self.git("init", "-q")
        (self.repo / "base").write_text("source\n")
        self.git("add", "base")
        self.git("commit", "-qm", "initial")
        self.output = self.root / "results"
        self.policy = self.root / "policy.json"
        self.policy.write_text(json.dumps({"repositories": {str(self.repo): {"commands": [TASK]}}}))
        self.config = {
            "repository": str(self.repo), "output": str(self.root / "runs"),
            "policy": str(self.policy), "members": {pwd.getpwuid(os.geteuid()).pw_name: "runner"},
        }
        self.host("a")
        self.host("b")
        self.transport = self.root / "fake-ssh"
        self.transport.write_text(f"""#!{sys.executable}
import os, sys
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from cow_agent import remote
assert sys.argv[-3] == '--' and sys.argv[-1] == remote.ENDPOINT
assert '-oStrictHostKeyChecking=yes' in sys.argv and '-oForwardAgent=no' in sys.argv
os.environ['SSH_ORIGINAL_COMMAND'] = sys.argv[-1]
config = Path(__file__).with_name(sys.argv[-2] + '.json')
sys.exit(remote.main(['worker', '--config', str(config)]))
""")
        self.transport.chmod(0o700)

    def git(self, *args):
        return subprocess.check_output([
            "git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Test",
            "-c", "user.email=test@example.org", *args,
        ], cwd=self.repo)

    def host(self, alias, **overrides):
        path = self.root / f"{alias}.json"
        path.write_text(json.dumps({**self.config, **overrides}))
        path.chmod(0o600)

    def dispatch(self, *args, success=True):
        script = f"""import sys
sys.path.insert(0, {str(ROOT)!r})
from cow_agent import remote
remote.SSH = {str(self.transport)!r}
sys.exit(remote.main(sys.argv[1:]))
"""
        result = subprocess.run([sys.executable, "-I", "-c", script, *args],
                                cwd=self.repo, timeout=25, capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, success, result.stderr + result.stdout)
        return result

    def test_identity_and_denials(self):
        account = pwd.getpwuid(os.geteuid()).pw_name
        self.host("a", members={account: "viewer"})
        result = self.dispatch("info", "--host", "a")
        identity = json.loads(result.stdout)[0]["worker"]
        self.assertEqual((identity["role"], identity["account"]), ("viewer", account))
        for alias, override in [("a", None), ("b", {"members": {}}), ("c", {"max_tasks": 1})]:
            if override:
                self.host(alias, **override)
            self.dispatch("run", "--host", alias, "-n", "2", "--output", self.output,
                          "--", *TASK, success=False)
        self.host("a")
        self.dispatch("run", "--host", "a", "--output", self.output,
                      "--", "sh", "-c", "echo rejected", success=False)
        self.dispatch("info", "--host", "host with spaces", success=False)
        self.assertFalse((self.root / "runs").exists())

    @unittest.skipUnless(sys.platform == "darwin" or shutil.which("bwrap"), "requires worker sandbox")
    def test_two_workers_and_global_task_numbers(self):
        if sys.platform == "linux" and subprocess.run(
            ["bwrap", "--unshare-all", "--ro-bind", "/", "/", "--", "/bin/true"], capture_output=True
        ).returncode:
            self.skipTest("kernel restricts user namespaces")
        result = self.dispatch("run", "--host", "a", "--host", "b", "-j", "3", "-n", "5",
                               "--output", self.output, "--", *TASK)
        report = json.loads(result.stdout)
        self.assertEqual([item["patches"] for item in report], [[1, 2, 3], [4, 5]])
        folder, = self.output.glob("remote-*")
        self.assertEqual(json.loads((folder / "report.json").read_text()), report)
        run = history.Journal(folder).read(private=True)
        self.assertEqual(run["state"], "completed")
        self.assertTrue(run["options"]["remote"])
        self.assertTrue(all(task["tree"] for task in run["tasks"]))
        for n in range(1, 6):
            patch = folder / f"{n}.patch"
            self.assertIn(f"+{n}/5\n", patch.read_text())
            self.git("apply", "--check", patch)
        self.assertEqual(self.git("status", "--porcelain"), b"")

        self.host("b", members={})
        failed = self.dispatch("run", "--host", "a", "--host", "b", "-n", "2", "--output",
                               self.output, "--", *TASK, success=False)
        success, denied = json.loads(failed.stdout)
        self.assertEqual(success["patches"], [1], failed.stdout + failed.stderr)
        self.assertEqual(denied["patches"], [])

    def test_host_timeout_marks_missing_tasks(self):
        self.transport.write_text("#!/bin/sh\nexec sleep 30\n")
        result = self.dispatch("run", "--host", "a", "--timeout", "1", "--output",
                               self.output, "--", *TASK, success=False)
        self.assertEqual(result.returncode, 124, result.stderr)
        folder, = self.output.glob("remote-*")
        batch = history.Journal(folder).read()
        self.assertEqual(batch["tasks"][0]["state"], "interrupted")
        self.assertFalse(history.busy(folder))

    def test_incomplete_or_unusable_patches_are_rejected(self):
        base = self.git("rev-parse", "HEAD").decode().strip()
        request = {"base": base, "offset": 0, "count": 1}
        header = remote.encode({"version": 1, "base": base, "run": "worker-local"})
        packets = [
            remote.encode({"number": 2, "bytes": 0}),
            remote.encode({"number": 1, "bytes": remote.PATCH_LIMIT + 1}),
            remote.encode({"number": 1, "bytes": 5}) + b"bad",
            remote.encode({"number": 1, "bytes": 3, "tree": base}) + b"bad",
            remote.encode({"number": 1, "bytes": 0, "tree": "mismatch"}),
            remote.encode({"exit": 0}),
        ]

        async def receive(packet):
            reader = asyncio.StreamReader()
            reader.feed_data(header + packet)
            reader.feed_eof()
            await remote.collect(reader, request, self.repo, self.root, {"patches": []})

        changed = remote.encode({"number": 1, "bytes": 0, "patch_digest": "0" * 64})
        with self.assertRaisesRegex(ValueError, "recorded digest"):
            asyncio.run(receive(changed))
        for packet in packets:
            with self.assertRaises((EOFError, ValueError, subprocess.CalledProcessError)):
                asyncio.run(receive(packet))
            self.assertFalse(list(self.root.glob("*.partial")))
            self.assertFalse(list(self.root.glob("*.patch")))

    def test_worker_refuses_different_commit(self):
        request = {"action": "run", "version": 1, "base": "different"}
        result = subprocess.run(
            [self.transport, "-oStrictHostKeyChecking=yes", "-oForwardAgent=no", "--", "a", remote.ENDPOINT],
            input=remote.encode(request), capture_output=True, timeout=10,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Worker HEAD differs", result.stderr)


if __name__ == "__main__":
    unittest.main()
