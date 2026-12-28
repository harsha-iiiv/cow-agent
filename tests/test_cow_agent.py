import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


LAUNCHER = (Path(__file__).resolve().parents[1] / "cow-agent")


@unittest.skipUnless(sys.platform in ("darwin", "linux"), "requires APFS or Linux reflinks")
class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.output = root / "results"
        self.repo = root / "source repo"
        self.repo.mkdir()
        self.git("init", "-q")
        (self.repo / "main").write_text("base\n")
        (self.repo / "Cargo.toml").touch()
        (self.repo / "link").symlink_to("main")
        self.git("add", ".")
        self.git("commit", "-qm", "base")

    def git(self, *args):
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Test",
                        "-c", "user.email=test@example.org", *args], cwd=self.repo, check=True)

    def launch(self, *args, expected=0):
        result = subprocess.run([sys.executable, LAUNCHER, "--output", self.output, *args],
                                cwd=self.repo, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, expected, result.stderr)
        batch, = self.output.iterdir()
        self.assertFalse((batch / "seed").exists())
        return batch

    def test_concurrent_isolation_and_patches(self):
        (self.repo / "main").write_text("unfinished\n")
        (self.repo / ".env").write_text("untracked")
        for name in ("node_modules", ".venv", "target"):
            cache = self.repo / name
            cache.mkdir()
            (cache / "content").write_text("original")
        batch = self.launch("-n", "3", "--", "sh", "-ec", """
            test "$(cat link)" = base
            test ! -e .env
            for dir in node_modules .venv target; do
                test "$(cat "$dir/content")" = original
                echo changed > "$dir/content"
            done
            echo "$AGENT_INDEX" > link
            git add main
            git -c core.hooksPath=/dev/null -c user.name=Test -c user.email=test@example.org commit -qm update
            rm Cargo.toml
            printf '\\000binary' > new.bin
        """)
        self.assertFalse(list(batch.glob("work-*")))
        self.assertEqual((self.repo / "main").read_text(), "unfinished\n")
        for content in self.repo.glob("*/content"):
            self.assertEqual(content.read_text(), "original")
        for number in range(1, 4):
            path = batch / f"{number}.patch"
            self.git("apply", "--cached", "--check", path)
            patch = path.read_text()
            self.assertIn(f"+{number}\n", patch)
            self.assertIn("GIT binary patch", patch)
            self.assertIn("deleted file mode", patch)
            self.assertNotIn("content", patch)

    def test_nonzero_exit_still_exports(self):
        batch = self.launch("--", "sh", "-c", "echo partial > new; exit 7", expected=7)
        self.assertIn("+partial", (batch / "1.patch").read_text())
        self.assertFalse((batch / "work-1").exists())

    def test_final_tree_includes_edits_after_commit(self):
        batch = self.launch("--", "sh", "-ec", """
            echo committed > main
            git -c core.hooksPath=/dev/null -c user.name=Test -c user.email=test@example.org commit -qam update
            echo edited_after_commit > main
            echo staged > staged
            git add staged
            echo untracked > extra.txt
        """)
        patch = batch / "1.patch"
        self.git("apply", patch)
        self.assertEqual((self.repo / "main").read_text(), "edited_after_commit\n")
        self.assertEqual((self.repo / "extra.txt").read_text(), "untracked\n")
        self.assertEqual((self.repo / "staged").read_text(), "staged\n")

    def test_nested_repository_retained_for_recovery(self):
        batch = self.launch("--", "sh", "-ec", """
            git init -q nested
            echo recover > nested/new
            git -C nested add new
            git -C nested -c core.hooksPath=/dev/null -c user.name=Test -c user.email=test@example.org commit -qm local
        """, expected=1)
        self.assertEqual((batch / "work-1/nested/new").read_text(), "recover\n")
        self.assertFalse((batch / "1.patch").exists())

    def test_empty_run(self):
        batch = self.launch("--", "true")
        self.assertEqual((batch / "1.patch").stat().st_size, 0)
        self.assertFalse((batch / "work-1").exists())

    def test_output_inside_source_is_rejected(self):
        result = subprocess.run([sys.executable, LAUNCHER, "--output", self.repo / "bad", "--", "true"],
                                cwd=self.repo, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.repo / "bad").exists())

    def test_failed_export_keeps_workspace(self):
        batch = self.launch("--", "sh", "-ec", "echo recover > new; mv .git/index .git/saved", expected=1)
        self.assertEqual((batch / "work-1/new").read_text(), "recover\n")
        self.assertFalse((batch / "1.patch").exists())


if __name__ == "__main__":
    unittest.main()
