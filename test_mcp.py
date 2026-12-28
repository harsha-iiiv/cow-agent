import asyncio
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


HAS_MCP = sys.version_info >= (3, 11) and importlib.util.find_spec("mcp") is not None
if HAS_MCP:
    from mcp import Client, StdioServerParameters


@unittest.skipUnless(sys.platform == "darwin" and HAS_MCP, "requires macOS and cow-agent[mcp]")
class ServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.repo = root / "sample repo"
        self.output = root / "results"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        (self.repo / "main").write_text("base\n")
        subprocess.run(["git", "add", "main"], cwd=self.repo, check=True)
        subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Test",
             "-c", "user.email=test@example.org", "commit", "-qm", "base"],
            cwd=self.repo, check=True,
        )
        executable = os.environ.get("COW_AGENT_TEST_BIN")
        launcher = [] if executable else [str(Path(__file__).resolve().with_name("cow-agent"))]
        self.server = StdioServerParameters(
            command=executable or sys.executable,
            args=[*launcher, "mcp", "--repo", str(self.repo), "--output", str(self.output)],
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

    async def test_bad_requests(self):
        async with Client(self.server, read_timeout_seconds=10) as client:
            for args in ({"command": []}, {"command": ["true"], "jobs": 0},
                         {"command": ["true"], "count": 101}):
                result = await client.call_tool("cow_start_batch", args)
                self.assertTrue(result.is_error)
            result = await client.call_tool("cow_read_patch", {"batch_id": "../private", "agent": 1})
            self.assertTrue(result.is_error)
            self.assertEqual((await self.call(client, "cow_list_batches"))["batches"], [])


if __name__ == "__main__":
    unittest.main()
