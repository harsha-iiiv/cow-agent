import asyncio
import errno
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


HAS_MCP = sys.version_info >= (3, 11) and importlib.util.find_spec("mcp") is not None
if HAS_MCP:
    from mcp import Client, StdioServerParameters


@unittest.skipUnless(sys.platform in ("darwin", "linux") and HAS_MCP, "requires macOS/Linux and cow-agent-cli[mcp]")
class ServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.repo = root / "sample repo"
        self.output = root / "results"
        self.repo.mkdir()
        if sys.platform == "linux":
            from cow_agent.storage import clone

            probe = root / "probe"
            probe.write_bytes(b"reflink")
            try:
                clone(probe, root / "copy")
            except OSError as error:
                if error.errno in (errno.ENOTSUP, errno.ENOTTY, errno.EXDEV, errno.ENOSYS, errno.EINVAL):
                    self.skipTest(f"Temporary volume lacks reflinks: {error}")
                raise
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        (self.repo / "main").write_text("base\n")
        subprocess.run(["git", "add", "main"], cwd=self.repo, check=True)
        subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Test",
             "-c", "user.email=test@example.org", "commit", "-qm", "base"],
            cwd=self.repo, check=True,
        )
        executable = os.environ.get("COW_AGENT_TEST_BIN")
        launcher = [] if executable else [str((Path(__file__).resolve().parents[1] / "cow-agent"))]
        self.server = StdioServerParameters(
            command=executable or sys.executable,
            args=[*launcher, "mcp", "--repo", str(self.repo), "--output", str(self.output)],
            env={"HOME": str(root)},
        )

    async def call(self, client, name, **args):
        result = await client.call_tool(name, args)
        self.assertFalse(result.is_error, result.content)
        self.assertIsInstance(result.structured_content, dict)
        return result.structured_content

    async def finish(self, client, batch_id):
        async with asyncio.timeout(15):
            while True:
                result = await self.call(client, "cow_batch_status", batch_id=batch_id)
                if result["state"] not in ("running", "cancelling"):
                    return result
                await asyncio.sleep(0.05)

    async def test_discovery_batch_and_patch_pages(self):
        async with Client(self.server, read_timeout_seconds=10) as client:
            tools = (await client.list_tools()).tools
            self.assertEqual({t.name for t in tools}, {
                "cow_start_batch", "cow_list_batches", "cow_batch_status",
                "cow_read_patch", "cow_cancel_batch",
            })
            command = [sys.executable, "-c", """
import os
from pathlib import Path
print("noise" * 30000)
Path("main").write_text("agent " + os.environ["AGENT_INDEX"] + "\\n" + "🍎" * 10000)
"""]
            batch = await self.call(client, "cow_start_batch", command=command, count=3, jobs=2)
            listing = await self.call(client, "cow_list_batches")
            self.assertEqual(listing["repository"], str(self.repo))
            self.assertEqual(listing["batches"][0]["batch_id"], batch["batch_id"])
            done = await self.finish(client, batch["batch_id"])
            self.assertEqual(done["state"], "completed", done)
            self.assertEqual(done["patches"], [1, 2, 3])
            self.assertEqual(done["workspaces"], [])
            self.assertLessEqual(len(done["output_tail"]), 8192)
            args = dict(batch_id=batch["batch_id"], agent=2)
            first = await self.call(client, "cow_read_patch", **args)
            second = await self.call(client, "cow_read_patch", **args, offset=first["next_offset"])
            self.assertIsNone(second["next_offset"])
            path = Path(first["path"])
            self.assertEqual(first["text"] + second["text"], path.read_text())
            self.assertIn("+agent 2", first["text"])
            self.assertEqual((self.repo / "main").read_text(), "base\n")
            path.unlink()
            path.symlink_to(self.repo / "main")
            self.assertTrue((await client.call_tool("cow_read_patch", args)).is_error)

    async def test_cancel_recovers_partial_changes_and_keeps_session_usable(self):
        async with Client(self.server, read_timeout_seconds=10) as client:
            job = await self.call(client, "cow_start_batch", count=2, jobs=1,
                                  command=["sh", "-c", "echo partial > main && echo ready && exec sleep 30"])
            key = job["batch_id"]
            async with asyncio.timeout(10):
                while True:
                    state = await self.call(client, "cow_batch_status", batch_id=key)
                    if "ready" in state["output_tail"]:
                        break
                    await asyncio.sleep(0.05)
            await self.call(client, "cow_cancel_batch", batch_id=key)
            done = await self.finish(client, key)
            self.assertEqual(done["state"], "cancelled", done)
            self.assertEqual(done["patches"], [1])
            patch = await self.call(client, "cow_read_patch", batch_id=key, agent=1)
            self.assertIn("+partial", patch["text"])
            again = await self.call(client, "cow_cancel_batch", batch_id=key)
            self.assertEqual(again["state"], "cancelled")
            later = await self.call(client, "cow_start_batch", command=["sh", "-c", "exit 7"])
            result = await self.finish(client, later["batch_id"])
            self.assertEqual((result["state"], result["exit_code"]), ("failed", 7))

    async def test_disconnect_during_run(self):
        async with Client(self.server, mode="legacy", read_timeout_seconds=10) as client:
            job = await self.call(client, "cow_start_batch",
                                  command=["sh", "-c", "echo saving > main && echo ready && exec sleep 30"])
            async with asyncio.timeout(10):
                while True:
                    state = await self.call(client, "cow_batch_status", batch_id=job["batch_id"])
                    if "ready" in state["output_tail"]:
                        break
                    await asyncio.sleep(0.05)
        folder = Path(state["output"])
        async with asyncio.timeout(8):
            while (folder / "work-1").exists() or (folder / "seed").exists():
                await asyncio.sleep(0.05)
        self.assertIn("+saving", (folder / "1.patch").read_text())
        async with Client(self.server, read_timeout_seconds=10) as client:
            done = await self.finish(client, job["batch_id"])
            self.assertEqual(done["state"], "cancelled", done)
            self.assertNotIn("output_tail", done)

    async def test_detach_and_retry_after_disconnect(self):
        from cow_agent.history import Journal

        marker = self.output.parent / "runs"
        release = self.output.parent / "release"
        command = [sys.executable, "-c", """
import sys, time
from pathlib import Path
with Path(sys.argv[1]).open("a") as stream:
    print("once", file=stream)
for _ in range(300):
    if Path(sys.argv[2]).exists():
        break
    time.sleep(0.05)
else:
    sys.exit(9)
print("private-output" * 10000)
Path("main").write_text("survived")
""", str(marker), str(release)]
        args = dict(command=command, detach=True, idempotency_key="secret-request-key",
                    timeout=20, retries=1, min_free_mib=1)
        async with Client(self.server, mode="legacy", read_timeout_seconds=10) as client:
            job = await self.call(client, "cow_start_batch", **args)
            batch_id = job["batch_id"]
            self.assertTrue(job["detach"])
        async with Client(self.server, read_timeout_seconds=10) as client:
            duplicate = await self.call(client, "cow_start_batch", **args)
            self.assertEqual(duplicate["batch_id"], batch_id)
            self.assertEqual(duplicate["state"], "running", duplicate)
            self.assertTrue((await client.call_tool("cow_cancel_batch", {"batch_id": batch_id})).is_error)
            release.touch()
            done = await self.finish(client, batch_id)
            self.assertEqual(done["state"], "completed", done)
            self.assertNotIn("output_tail", done)
            self.assertEqual(done["patches"], [1])
            options = Journal(Path(done["output"])).read(private=True)["options"]
            self.assertTrue(options["mcp_worker"])
            for field in ("timeout", "retries", "min_free_mib"):
                self.assertEqual(options[field], args[field])
            patch = await self.call(client, "cow_read_patch", batch_id=batch_id, agent=1)
            self.assertIn("+survived", patch["text"])
            again = await self.call(client, "cow_start_batch", **args)
            self.assertEqual(again["state"], "completed")
            self.assertEqual(again["batch_id"], batch_id)
            self.assertTrue((await client.call_tool("cow_start_batch", dict(args, retries=2))).is_error)
            listing = await self.call(client, "cow_list_batches")
            self.assertEqual(listing["batches"], [again])
        self.assertEqual(marker.read_text(), "once\n")
        self.assertEqual(stat.S_IMODE((self.output / ".mcp").stat().st_mode), 0o700)
        for database in self.output.rglob("*.db"):
            self.assertEqual(stat.S_IMODE(database.stat().st_mode), 0o600)
            data = database.read_bytes()
            self.assertNotIn(b"private-output", data)
            self.assertNotIn(b"secret-request-key", data)

    async def test_low_disk_pause_persists(self):
        args = dict(command=["true"], min_free_mib=10**12, idempotency_key="low-disk")
        async with Client(self.server) as client:
            job = await self.call(client, "cow_start_batch", **args)
            paused = await self.finish(client, job["batch_id"])
            self.assertEqual(paused["state"], "paused", paused)
        async with Client(self.server) as client:
            retry = await self.call(client, "cow_start_batch", **args)
            self.assertEqual(retry["batch_id"], job["batch_id"])
            self.assertEqual(retry["state"], "paused")

    async def test_simultaneous_claim_and_owner_only_cancellation(self):
        args = dict(command=["sh", "-c", "echo ready && exec sleep 30"], idempotency_key="same")
        async with Client(self.server) as first, Client(self.server) as second:
            results = await asyncio.gather(*(self.call(client, "cow_start_batch", **args)
                                             for client in (first, second)))
            key = results[0]["batch_id"]
            self.assertEqual(results[1]["batch_id"], key)
            self.assertEqual(len(list(self.output.glob("mcp-*"))), 1)
            async with asyncio.timeout(10):
                while True:
                    statuses = [await self.call(client, "cow_batch_status", batch_id=key)
                                for client in (first, second)]
                    if any("ready" in status.get("output_tail", "") for status in statuses):
                        break
                    await asyncio.sleep(0.05)
            owner, observer = (first, second) if "output_tail" in statuses[0] else (second, first)
            self.assertTrue((await observer.call_tool("cow_cancel_batch", {"batch_id": key})).is_error)
            await self.call(owner, "cow_cancel_batch", batch_id=key)
            self.assertEqual((await self.finish(observer, key))["state"], "cancelled")

    async def test_policy_and_repository_scope(self):
        command = ["/bin/echo", "private-command-output"]
        args = dict(command=command, idempotency_key="example")
        async with Client(self.server) as client:
            original = await self.call(client, "cow_start_batch", **args)
            done = await self.finish(client, original["batch_id"])
            self.assertIn("private-command-output", done["output_tail"])
        policy = self.output.parent / "trusted.json"
        rule = {"commands": [command], "allow_mcp": True}
        policy.write_text(json.dumps({"repositories": {str(self.repo): rule}}))
        restricted = self.server.model_copy(update={"args": [*self.server.args, "--policy", str(policy)]})
        async with Client(restricted) as client:
            self.assertEqual((await self.call(client, "cow_list_batches"))["batches"], [])
            old = {"batch_id": original["batch_id"]}
            self.assertTrue((await client.call_tool("cow_batch_status", old)).is_error)
            self.assertTrue((await client.call_tool("cow_read_patch", dict(old, agent=1))).is_error)
            for denied in (dict(args, command=["true"]), dict(args, install=True)):
                self.assertTrue((await client.call_tool("cow_start_batch", denied)).is_error)
            job = await self.call(client, "cow_start_batch", **args)
            self.assertNotEqual(job["batch_id"], original["batch_id"])
            done = await self.finish(client, job["batch_id"])
            self.assertNotIn("output_tail", done)
            self.assertNotIn("private-command-output", str(done))
        rule["allow_mcp"] = False
        policy.write_text(json.dumps({"repositories": {str(self.repo): rule}}))
        async with Client(restricted) as client:
            self.assertEqual((await self.call(client, "cow_list_batches"))["batches"], [])
            self.assertTrue((await client.call_tool("cow_start_batch", args)).is_error)
        other = self.repo.with_name("other")
        subprocess.run(["git", "clone", "-q", self.repo, other], check=True)
        other_args = [str(other) if arg == str(self.repo) else arg for arg in self.server.args]
        async with Client(self.server.model_copy(update={"args": other_args})) as client:
            self.assertEqual((await self.call(client, "cow_list_batches"))["batches"], [])
            self.assertTrue((await client.call_tool("cow_batch_status", old)).is_error)

    async def test_bad_requests(self):
        async with Client(self.server, read_timeout_seconds=10) as client:
            for args in ({"command": []}, {"command": ["true"], "jobs": 0},
                         {"command": ["true"], "count": 101}, {"command": ["true"], "timeout": -1},
                         {"command": ["true"], "retries": 11},
                         {"command": ["true"], "retries": -1}, {"command": ["true"], "min_free_mib": -1},
                         {"command": ["true"], "idempotency_key": " "}):
                result = await client.call_tool("cow_start_batch", args)
                self.assertTrue(result.is_error)
            result = await client.call_tool("cow_read_patch", {"batch_id": "../private", "agent": 1})
            self.assertTrue(result.is_error)
            self.assertEqual((await self.call(client, "cow_list_batches"))["batches"], [])


if __name__ == "__main__":
    unittest.main()
