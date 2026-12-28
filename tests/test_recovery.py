"""End-to-end checks of supervisor failure and persistent CLI state."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from cow_agent.history import Journal, SCHEMA


BIN = os.environ.get("COW_AGENT_TEST_BIN")
CLI = [BIN] if BIN else [sys.executable, (Path(__file__).resolve().parents[1] / "cow-agent")]


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "source"
        self.output = self.root / "runs"
        self.repo.mkdir()
        self.git("init", "-q")
        (self.repo / "file").write_text("base\n")
        self.git("add", "file")
        self.git("commit", "-qm", "base")

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        "-c", "core.hooksPath=/dev/null", *args], cwd=self.repo, check=True)

    def cli(self, *args, expected=0):
        result = subprocess.run([*CLI, *args], cwd=self.repo, timeout=20, capture_output=True, text=True)
        self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
        return result.stdout

    def launch(self, *args, expected=0):
        self.cli("--output", self.output, *args, expected=expected)
        batch, = self.output.glob("batch-*")
        return batch

    def test_simultaneous_completions_queue_before_sqlite_timeout(self):
        count = 8
        batch = self.launch("--min-free-mib", str(1 << 40), "-n", str(count), "--", "true", expected=75)
        journal = Journal(batch)
        ready = threading.Barrier(count, timeout=10)
        connect = sqlite3.connect

        def no_wait(*args, **kwargs):
            # Compress the busy timeout to reproduce a burst of slow commits.
            kwargs["timeout"] = 0
            return connect(*args, **kwargs)

        def finish(number):
            ready.wait()
            with journal.connect(write=True) as db:
                journal.event(db, "completed", number)
                time.sleep(0.01)

        with patch("cow_agent.history.sqlite3.connect", no_wait), ThreadPoolExecutor(count) as pool:
            list(pool.map(finish, range(1, count + 1)))
        completed = [row["number"] for row in journal.events() if row["event"] == "completed"]
        self.assertCountEqual(completed, range(1, count + 1))

    def test_disk_pause_respects_saved_limits_and_explicit_override(self):
        command = ["sh", "-c", 'echo "$AGENT_INDEX" > file']
        batch = self.launch("--min-free-mib", str(1 << 40), "-n", "2", "-j", "1",
                            "--", *command, expected=75)
        self.assertEqual(json.loads(self.cli("status", batch))["state"], "paused")
        resume = ["resume", batch, "--output", self.output]
        self.cli(*resume, "--", "true", expected=1)
        self.cli(*resume, "--", *command, expected=75)
        self.assertFalse(list(batch.glob("*.patch")))
        self.cli(*resume, "--min-free-mib", "0", "--", *command)
        info = json.loads(self.cli("status", batch))
        self.assertEqual((info["state"], info["jobs"], info["count"]), ("completed", 1, 2))
        for n in (1, 2):
            self.assertIn(f"+{n}\n", (batch / f"{n}.patch").read_text())

    def test_resume_timeout_retry_and_audit_privacy(self):
        marker = "sensitive-user-argument-24394"
        command = ["sh", "-ec", """
            echo "$AGENT_ATTEMPT" > file
            if [ "$AGENT_ATTEMPT" = 1 ]; then exec sleep 8; fi
            echo '{"provider":"fixture","input_tokens":6,"output_tokens":2}' > "$COW_USAGE_FILE"
        """, marker]
        batch = self.launch("--min-free-mib", str(1 << 40), "--timeout", "0.75",
                            "--retries", "1", "--", *command, expected=75)
        self.cli("resume", batch, "--output", self.output, "--min-free-mib", "0", "--", *command)
        self.assertIn("+1\n", (batch / "attempts/1-1.patch").read_text())
        patch = (batch / "1.patch").read_text()
        self.assertIn("+2\n", patch)
        self.assertNotIn(".cow-usage.json", patch)
        status = json.loads(self.cli("status", batch))
        task, = status["tasks"]
        self.assertEqual((task["state"], task["attempt"], task["input_tokens"]), ("completed", 2, 6))
        audit = json.loads(self.cli("audit", batch))
        retries = [event for event in audit if event["event"] == "retrying"]
        self.assertEqual([event["details"]["exit_code"] for event in retries], [124])
        self.assertNotIn(marker, json.dumps([status, audit]))
        self.assertNotIn(marker.encode(), (batch / "jobs.db").read_bytes())

    def test_timeout_keeps_partial_patch(self):
        batch = self.launch("--timeout", "0.75", "--", "sh", "-ec",
                            "echo unfinished > file && exec sleep 8", expected=124)
        info = json.loads(self.cli("status", batch))
        self.assertEqual(info["tasks"][0]["state"], "timed_out")
        self.assertIn("+unfinished", (batch / "1.patch").read_text())
        self.assertFalse((batch / "work-1").exists())

    def test_read_only_dependencies_are_cleaned_after_retries(self):
        package = self.repo / "node_modules" / "dep"
        package.mkdir(parents=True)
        (package / "payload").write_text("shared")
        (package / "link").symlink_to(self.repo)
        package.chmod(0o555)
        self.addCleanup(package.chmod, 0o755)
        source_mode = self.repo.stat().st_mode
        batch = self.launch("--retries", "1", "--", "sh", "-ec", """
            test -r node_modules/dep/payload
            echo "$AGENT_ATTEMPT" > file
            test "$AGENT_ATTEMPT" = 2
        """)
        self.assertFalse((batch / "seed").exists())
        self.assertFalse((batch / "work-1").exists())
        self.assertIn("+1\n", (batch / "attempts/1-1.patch").read_text())
        self.assertIn("+2\n", (batch / "1.patch").read_text())
        self.assertEqual(self.repo.stat().st_mode, source_mode)
        self.assertEqual(package.stat().st_mode & 0o777, 0o555)
        self.assertEqual((package / "payload").read_text(), "shared")

    def test_recovery_and_resume_reject_modified_patch_even_if_tree_matches(self):
        command = ["sh", "-ec", "echo edited > file"]
        batch = self.launch("--", *command)
        patch = batch / "1.patch"
        original = patch.read_bytes()
        patch.write_bytes(b"Unexpected header\n" + original)
        self.git("apply", "--check", patch)
        self.cli("recover", batch, expected=1)
        self.cli("resume", batch, "--", *command, expected=1)
        patch.write_bytes(original)
        self.cli("resume", batch, "--", *command)
        self.assertEqual(json.loads(self.cli("status", batch))["tasks"][0]["attempt"], 1)

    def test_resume_after_interrupted_retry_checks_archived_patch(self):
        command = ["sh", "-ec", 'echo "$AGENT_ATTEMPT" > file']
        batch = self.launch("--", *command)
        with closing(sqlite3.connect(batch / "jobs.db")) as db:
            db.execute("UPDATE tasks SET state='retrying'")
            db.commit()
        archive = batch / "attempts/1-1.patch"
        archive.parent.mkdir()
        (batch / "1.patch").rename(archive)
        original = archive.read_bytes()
        archive.write_bytes(b"Unexpected header\n" + original)
        self.cli("resume", batch, "--", *command, expected=1)
        self.assertFalse((batch / "1.patch").exists())
        archive.write_bytes(original)
        self.cli("resume", batch, "--", *command)
        self.assertIn("+2\n", (batch / "1.patch").read_text())
        self.assertEqual(archive.read_bytes(), original)

    def test_gc_reports_incomplete_journal_and_continues(self):
        partial = self.output / "batch-partial"
        partial.mkdir(parents=True)
        (partial / "jobs.lock").touch()
        with closing(sqlite3.connect(partial / "jobs.db")) as db:
            db.executescript(SCHEMA)
        item, = json.loads(self.cli("gc", "--output", self.output, "--apply", expected=1))
        self.assertEqual(item["path"], str(partial))
        self.assertIn("interrupted", item["error"])
        self.assertTrue((partial / "jobs.db").exists())
        self.cli("--output", self.output, "--retention-days", "1", "--", "true")

    def test_supervisor_crash_lease_recovery_and_resume(self):
        # The child exits voluntarily after the test observes the inherited lease.
        ready, release = self.root / "ready", self.root / "release"
        command = [sys.executable, "-c", """
import os, sys, time
from pathlib import Path
index, attempt = os.environ['AGENT_INDEX'], os.environ['AGENT_ATTEMPT']
Path('file').write_text(index + '-' + attempt + '\\n')
if (index, attempt) == ('2', '1'):
    Path(sys.argv[1]).touch()
    deadline = time.monotonic() + 10
    while not Path(sys.argv[2]).exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    Path('file').write_text('saved after crash\\n')
""", str(ready), str(release)]
        argv = [*CLI, "--output", self.output, "-n", "3", "-j", "1", "--", *command]
        with subprocess.Popen(argv, cwd=self.repo, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) as supervisor:
            try:
                deadline = time.monotonic() + 15
                while not ready.exists():
                    self.assertIsNone(supervisor.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                batch, = self.output.glob("batch-*")
                first = batch / "1.patch"
                original = (first.stat().st_ino, first.read_bytes())
                self.cli("recover", batch, expected=1)
                supervisor.kill()
                supervisor.wait(timeout=5)
                self.cli("recover", batch, expected=1)
                self.assertTrue((batch / "work-2").exists())
            finally:
                release.touch()
                if supervisor.poll() is None:
                    supervisor.terminate()
        deadline = time.monotonic() + 10
        while json.loads(self.cli("status", batch))["state"] == "running":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        recovered = json.loads(self.cli("recover", batch))
        self.assertEqual(recovered["state"], "interrupted")
        self.assertEqual([task["state"] for task in recovered["tasks"]], ["completed", "recovered", "pending"])
        saved = (batch / "2.patch").read_bytes()
        self.assertIn(b"+saved after crash", saved)
        self.cli("resume", batch, "--output", self.output, "--", *command)
        self.assertEqual((first.stat().st_ino, first.read_bytes()), original)
        self.assertEqual((batch / "attempts/2-1.patch").read_bytes(), saved)
        self.assertIn("+2-2", (batch / "2.patch").read_text())
        self.assertIn("+3-1", (batch / "3.patch").read_text())
        for path in batch.glob("*.patch"):
            self.git("apply", "--check", path)
        self.assertFalse(list(batch.glob("work-*")))
        self.assertFalse((batch / "seed").exists())
        self.assertEqual((self.repo / "file").read_text(), "base\n")

    def test_gc_age_preview_and_verified_cleanup(self):
        batch = self.launch("--", "sh", "-ec", "echo recoverable > file && mv .git/index .git/saved",
                            expected=1)
        work = batch / "work-1"
        (work / ".git/saved").rename(work / ".git/index")
        gc = ["gc", "--output", self.output, "--older-than-days", "7"]
        self.assertEqual(json.loads(self.cli(*gc, "--apply")), [])
        with closing(sqlite3.connect(batch / "jobs.db")) as db:
            db.execute("UPDATE batch SET updated=?", (time.time() - 8 * 86400,))
            db.commit()
        item, = json.loads(self.cli(*gc))
        self.assertFalse(item["applied"])
        self.assertIn("work-1", item["workspaces"])
        self.assertTrue(work.exists())
        self.assertFalse((batch / "1.patch").exists())
        item, = json.loads(self.cli(*gc, "--apply"))
        self.assertTrue(item["applied"])
        self.assertFalse(work.exists())
        self.assertIn("+recoverable", (batch / "1.patch").read_text())
        self.assertEqual(json.loads(self.cli(*gc, "--apply")), [])


if __name__ == "__main__":
    unittest.main()
