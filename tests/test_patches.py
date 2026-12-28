import errno
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from cow_agent.history import Journal, lease
from cow_agent.storage import clone
from cow_agent.workspace import git, prepare


LAUNCHER = [sys.executable, (Path(__file__).resolve().parents[1] / "cow-agent")]
if "COW_AGENT_TEST_BIN" in os.environ:
    LAUNCHER = [os.environ["COW_AGENT_TEST_BIN"]]


class PatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "source repo"
        self.source.mkdir()
        git(self.source, "init", "-q")
        self.lines = "".join(f"line {i}\n" for i in range(30))
        self.file = self.source / "two words\nhere"
        self.file.write_text(self.lines)
        git(self.source, "add", ".")
        self.commit()
        self.base = git(self.source, "rev-parse", "HEAD").decode().strip()
        self.folder = self.root / "batch-test"
        self.folder.mkdir()
        (self.folder / "base").write_text(self.base + "\n")
        self.journal = Journal(self.folder)
        args = SimpleNamespace(count=7, jobs=2, command=["true"], index_offset=0, total_count=7,
                               timeout=0, retries=0, min_free_mib=0, memory_per_job_mib=0,
                               adaptive=False, mcp_worker=False, install=False, policy=None, disk_budget_mib=0)
        self.journal.create(self.source, self.base, args)
        self.dest = self.root / "restored"

    def commit(self):
        git(self.source, "-c", "user.name=Test", "-c", "user.email=test@example.org",
            "commit", "-qam", "test")

    def require_clone(self):
        try:
            clone(self.file, self.root / "probe")
        except OSError as error:
            if error.errno in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOTTY, errno.EXDEV, errno.ENOSYS):
                self.skipTest(f"Temporary volume lacks copy-on-write support: {error}")
            raise

    def save(self, agent):
        git(self.source, "add", "-A")
        path = self.folder / f"{agent}.patch"
        path.write_bytes(git(self.source, "diff", "--cached", "--binary", "--full-index"))
        tree = git(self.source, "write-tree").decode().strip()
        self.journal.task(agent, "completed", tree=tree)
        git(self.source, "restore", "--source=HEAD", "--staged", "--worktree", "--", ".")
        return path

    def command(self, action, *args, success=True, **env):
        result = subprocess.run([*LAUNCHER, action, self.folder, *map(str, args)], timeout=30,
                                cwd=self.root, env=dict(os.environ, **env), capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, success, result.stderr + result.stdout)
        if success:
            return json.loads(result.stdout)

    def test_restore_empty_patch_from_completed_batch(self):
        self.require_clone()
        output = self.root / "output"
        subprocess.run([*LAUNCHER, "--output", output, "--min-free-mib", "0", "--", "true"],
                       cwd=self.source, capture_output=True, timeout=30, check=True)
        self.folder, = output.iterdir()
        self.command("snapshot", 1, "empty")
        self.command("restore", 1, output / "../restored", "--snapshot", "empty")
        self.assertEqual(git(self.dest, "status", "--porcelain"), b"")
        self.assertEqual(git(self.dest, "rev-parse", "HEAD").decode().strip(), self.base)

    def test_conflicts_replay_overlapping_pairs_in_a_private_repository(self):
        for number, line in [(1, 1), (2, 1), (3, 28)]:
            self.file.write_text(self.lines.replace(f"line {line}\n", f"edit {number}\n"))
            self.save(number)
        (self.source / "nested").touch()
        self.save(4)
        (self.source / "nested").mkdir()
        (self.source / "nested/item").touch()
        self.save(5)
        self.save(6)
        self.file.write_text("staged")
        git(self.source, "add", ".")
        self.file.write_text("unstaged")
        meta = self.source / ".git"
        index = (meta / "index").read_bytes()
        objects = set((meta / "objects").rglob("*"))
        report = self.command("conflicts", GIT_INDEX_FILE=str(meta / "index"))
        self.assertEqual(report["patches"], [1, 2, 3, 4, 5, 6])
        self.assertEqual(report["missing"], [7])
        self.assertEqual([pair["agents"] for pair in report["overlaps"]],
                         [[1, 2], [1, 3], [2, 3], [4, 5]])
        self.assertEqual([pair["agents"] for pair in report["conflicts"]], [[1, 2], [4, 5]])
        self.assertEqual(report["conflicts"][0]["files"], [self.file.name])
        self.assertEqual((meta / "index").read_bytes(), index)
        self.assertEqual(set((meta / "objects").rglob("*")), objects)
        self.assertEqual(self.file.read_text(), "unstaged")

    def test_snapshot_running_workspace_and_restore_at_original_commit(self):
        self.require_clone()
        work = self.folder / "work-1"
        prepare(self.source, work, self.base, caches=False)
        (work / self.file.name).write_text("staged\n")
        git(work, "add", ".")
        (work / self.file.name).write_text("working\n")
        (work / "file.bin").write_bytes(b"\0new")
        index = (work / ".git/index").read_bytes()
        hooks = self.root / "hooks"
        hooks.mkdir()
        marker = self.root / "hook-ran"
        hook = hooks / "post-index-change"
        hook.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
        hook.chmod(0o700)
        git(work, "config", "core.hooksPath", hooks)
        config = self.root / "config"
        git(self.source, "config", "--file", config, "core.hooksPath", hooks)
        with lease(self.folder, create=True):
            self.journal.task(1, "running", attempt=1)
            snap = self.command("snapshot", 1, "first", GIT_CONFIG_GLOBAL=str(config))
            self.assertEqual((work / ".git/index").read_bytes(), index)
            self.assertEqual((work / self.file.name).read_text(), "working\n")
            (work / self.file.name).write_text("later")
            self.command("snapshot", 1, "first", success=False)
        self.file.write_text("new HEAD")
        self.commit()
        (self.source / "node_modules").mkdir()
        result = self.command("restore", 1, self.dest, "--snapshot", "first", GIT_CONFIG_GLOBAL=str(config))
        self.assertEqual(result["tree"], snap["tree"])
        self.assertEqual(git(self.dest, "rev-parse", "HEAD").decode().strip(), self.base)
        self.assertEqual((self.dest / self.file.name).read_text(), "working\n")
        self.assertEqual((self.dest / "file.bin").read_bytes(), b"\0new")
        self.assertFalse((self.dest / "node_modules").exists())
        self.assertFalse(marker.exists())
        self.assertEqual(self.file.read_text(), "new HEAD")
        self.assertEqual((work / self.file.name).read_text(), "later")

    def test_final_patch_snapshot_is_independent_and_verified(self):
        self.require_clone()
        self.file.write_text("finished")
        final = self.save(1)
        saved = Path(self.command("snapshot", 1, "done")["patch"])
        self.assertEqual(saved.read_bytes(), final.read_bytes())
        self.command("restore", 1, self.dest)
        self.assertEqual((self.dest / self.file.name).read_text(), "finished")
        final.write_bytes(b"")
        other = self.root / "other"
        self.command("restore", 1, other, success=False)
        self.command("snapshot", 1, "bad", success=False)
        self.command("conflicts", success=False)
        self.assertFalse(other.exists())
        self.command("restore", 1, other, "--snapshot", "done")
        self.assertEqual((other / self.file.name).read_text(), "finished")
        saved.chmod(0o600)
        saved.write_bytes(b"")
        self.command("restore", 1, self.root / "tampered", "--snapshot", "done", success=False)

    def test_reject_changed_patch_bytes_even_if_git_ignores_them(self):
        self.require_clone()
        self.file.write_text("finished")
        final = self.save(1)
        saved = Path(self.command("snapshot", 1, "original")["patch"])
        final.write_bytes(b"Unexpected header\n" + final.read_bytes())
        self.command("restore", 1, self.dest, success=False)
        self.command("conflicts", success=False)
        self.command("snapshot", 1, "modified", success=False)
        saved.chmod(0o600)
        saved.write_bytes(final.read_bytes())
        self.command("restore", 1, self.dest, "--snapshot", "original", success=False)
        self.assertFalse(self.dest.exists())

    def test_existing_destinations_and_linked_or_invalid_paths_are_rejected(self):
        final = self.save(1)
        self.dest.mkdir()
        self.command("restore", 1, self.dest, success=False)
        self.assertFalse(list(self.dest.iterdir()))
        marker = self.dest / "keep"
        marker.write_text("untouched")
        self.command("restore", 1, self.dest, success=False)
        self.command("restore", 1, self.source / "nested", success=False)
        (self.root / "alias").symlink_to(self.dest)
        self.command("restore", 1, self.root / "alias/child", success=False)
        self.command("snapshot", 1, "../escape", success=False)
        self.command("snapshot", 0, "bad", success=False)
        (self.folder / "work-1").symlink_to(self.source)
        self.command("snapshot", 1, "bad", success=False)
        (self.folder / "work-1").unlink()
        (self.folder / "snapshots").rmdir()
        (self.folder / "snapshots").symlink_to(self.dest)
        self.command("snapshot", 1, "bad", success=False)
        final.unlink()
        final.symlink_to(self.save(2))
        self.command("restore", 1, self.root / "bad", success=False)
        self.command("conflicts", success=False)
        self.assertEqual(list(self.dest.iterdir()), [marker])
        self.assertEqual(marker.read_text(), "untouched")

    def test_patch_creating_symlink_is_rejected(self):
        (self.source / "unsafe").symlink_to(self.root)
        self.save(1)
        self.command("restore", 1, self.dest, success=False)
        self.assertFalse(self.dest.exists())


if __name__ == "__main__":
    unittest.main()
