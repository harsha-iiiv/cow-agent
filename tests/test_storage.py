import ctypes
import errno
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cow_agent import storage


class StorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source"
        self.dest = self.root / "destination"

    def require_clone(self):
        probe = self.root / "probe"
        probe.write_bytes(b"clone probe")
        try:
            storage.clone(probe, self.root / "probe-clone")
        except OSError as error:
            if error.errno in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOTTY, errno.EXDEV, errno.ENOSYS, errno.EINVAL):
                self.skipTest(f"Temporary volume lacks copy-on-write support: {error}")
            raise

    def test_tree_metadata_links_and_write_isolation(self):
        self.require_clone()
        folder = self.source / "nested directory"
        folder.mkdir(parents=True)
        script = folder / "script"
        script.write_bytes(b"original")
        script.chmod(0o751)
        (folder / "empty").mkdir()
        (folder / "dangling").symlink_to("missing")
        (folder / "loop").symlink_to("..")
        folder.chmod(0o750)
        os.utime(script, (1700000000, 1700000000))
        os.utime(folder, (1700000010, 1700000010))

        storage.clone(self.source, self.dest)
        copy = self.dest / folder.name
        self.assertTrue((copy / "empty").is_dir())
        self.assertEqual(os.readlink(copy / "dangling"), "missing")
        self.assertEqual(os.readlink(copy / "loop"), "..")
        for original, cloned in [(folder, copy), (script, copy / "script")]:
            self.assertEqual(stat.S_IMODE(cloned.stat().st_mode), stat.S_IMODE(original.stat().st_mode))
            if sys.platform == "linux" or original.is_file():
                self.assertEqual(cloned.stat().st_mtime_ns, original.stat().st_mtime_ns)
        self.assertEqual((copy / "script").read_bytes(), b"original")
        (copy / "script").write_bytes(b"changed")
        self.assertEqual(script.read_bytes(), b"original")

    def test_root_link_and_existing_destinations(self):
        if sys.platform == "darwin":
            self.require_clone()
        self.source.symlink_to("missing")
        storage.clone(self.source, self.dest)
        self.assertEqual(os.readlink(self.dest), "missing")
        with self.assertRaises(FileExistsError):
            storage.clone(self.source, self.dest)
        self.assertEqual(os.readlink(self.dest), "missing")
        self.dest.unlink()
        self.dest.mkdir()
        sentinel = self.dest / "keep"
        sentinel.write_text("untouched")
        with self.assertRaises(FileExistsError):
            storage.clone(self.source, self.dest)
        self.assertEqual(sentinel.read_text(), "untouched")

    @unittest.skipUnless(sys.platform == "darwin", "APFS private allocation")
    def test_private_bytes_track_clone_and_write(self):
        self.require_clone()
        self.source.write_bytes(os.urandom(256 * 1024))
        storage.clone(self.source, self.dest)
        shared = storage.measure(self.dest)
        if shared["private_bytes"] is None:
            self.skipTest("Volume lacks ATTR_CMNEXT_PRIVATESIZE")
        self.assertGreater(shared["allocated_bytes"], 0)
        self.assertEqual(shared["private_bytes"], 0)
        with self.dest.open("r+b") as stream:
            stream.write(b"x" * 8192)
        self.assertGreater(storage.measure(self.dest)["private_bytes"], 0)
        self.assertEqual(storage.measure(self.dest)["logical_bytes"], self.source.stat().st_size)

    def test_measure_sparse_file_hardlinks_and_external_links(self):
        self.source.mkdir()
        nested = self.source / "nested"
        nested.mkdir()
        sparse = nested / "sparse"
        with sparse.open("wb") as stream:
            stream.seek(1024 * 1024)
            stream.write(b"x")
        os.link(sparse, self.source / "alias")
        self.dest.write_text("outside")
        (self.source / "link").symlink_to(self.dest)
        (self.source / "loop").symlink_to(self.source)
        (nested / "missing").symlink_to("no-such-file")
        info = sparse.stat()
        result = storage.measure(self.source)
        self.assertEqual(result["file_count"], 1)
        self.assertEqual(result["logical_bytes"], info.st_size)
        self.assertEqual(result["allocated_bytes"], info.st_blocks * 512)
        self.assertEqual(result, storage.measure(sparse))
        self.assertEqual(storage.measure(self.source / "link")["file_count"], 0)
        if sys.platform != "darwin":
            self.assertIsNone(result["private_bytes"])

    def test_unavailable_private_size_invalidates_total(self):
        self.source.mkdir()
        (self.source / "a").write_text("a")
        (self.source / "b").write_text("b")
        with patch.object(storage, "_getattrlist"), patch.object(storage, "_private_size", side_effect=[4096, None]):
            result = storage.measure(self.source)
        self.assertIsNone(result["private_bytes"])
        self.assertEqual(result["logical_bytes"], 2)
        self.assertEqual(result["file_count"], 2)

    def test_empty_tree_without_private_size(self):
        self.source.mkdir()
        with patch.object(storage, "_getattrlist", None):
            self.assertEqual(storage.measure(self.source), {
                "file_count": 0, "logical_bytes": 0, "allocated_bytes": 0, "private_bytes": None,
            })

    def test_unsupported_attribute_is_not_zero(self):
        self.source.touch()
        with patch.object(storage, "_getattrlist", return_value=0):
            self.assertIsNone(storage.measure(self.source)["private_bytes"])
        with patch.object(storage, "_getattrlist", return_value=-1):
            with patch.object(ctypes, "get_errno", return_value=errno.ENOTSUP):
                self.assertIsNone(storage.measure(self.source)["private_bytes"])
            with patch.object(ctypes, "get_errno", return_value=errno.EIO):
                with self.assertRaises(OSError):
                    storage.measure(self.source)

    @patch.object(sys, "platform", "linux")
    def test_linux_reflink_descriptors_and_metadata(self):
        self.source.mkdir()
        original = self.source / "script"
        original.write_text("original")
        original.chmod(0o751)
        (self.source / "link").symlink_to("script")
        os.utime(self.source, (1700000000, 1700000000))

        def check_ioctl(destination_fd, request, source_fd):
            self.assertEqual(request, storage._FICLONE)
            self.assertTrue(os.path.samestat(os.fstat(source_fd), original.stat()))
            self.assertTrue(os.path.samestat(os.fstat(destination_fd), (self.dest / "script").stat()))

        with patch.object(storage.fcntl, "ioctl", side_effect=check_ioctl) as ioctl:
            storage.clone(self.source, self.dest)
            ioctl.assert_called_once()
        self.assertEqual(os.readlink(self.dest / "link"), "script")
        self.assertEqual(self.dest.stat().st_mtime_ns, self.source.stat().st_mtime_ns)
        self.assertEqual(stat.S_IMODE((self.dest / "script").stat().st_mode), 0o751)

    @patch.object(sys, "platform", "linux")
    def test_reflink_failure_cleans_file_and_tree_without_copying(self):
        self.source.mkdir()
        original = self.source / "file"
        original.write_text("untouched")
        with patch.object(storage.fcntl, "ioctl", side_effect=OSError(errno.EOPNOTSUPP, "no reflinks")) as ioctl:
            for source in (original, self.source):
                with self.assertRaises(OSError) as error:
                    storage.clone(source, self.dest)
                self.assertEqual(error.exception.errno, errno.EOPNOTSUPP)
                self.assertFalse(os.path.lexists(self.dest))
            self.assertEqual(ioctl.call_count, 2)
        self.assertEqual(original.read_text(), "untouched")

    @patch.object(sys, "platform", "linux")
    def test_linux_rollback_after_metadata_failure(self):
        self.source.mkdir()
        nested = self.source / "nested"
        nested.mkdir()
        outside = self.root / "outside"
        outside.mkdir(mode=0o750)
        (nested / "link").symlink_to(outside)
        nested.chmod(0o555)
        self.addCleanup(nested.chmod, 0o700)
        original_mode = outside.stat().st_mode
        copystat = shutil.copystat

        def fail_at_root(source, destination, **kwargs):
            if destination == self.dest:
                raise OSError(errno.EIO, "metadata failure")
            copystat(source, destination, **kwargs)

        with patch.object(shutil, "copystat", side_effect=fail_at_root):
            with self.assertRaises(OSError) as error:
                storage.clone(self.source, self.dest)
        self.assertEqual(error.exception.errno, errno.EIO)
        self.assertFalse(self.dest.exists())
        self.assertEqual(outside.stat().st_mode, original_mode)
        self.assertTrue((nested / "link").is_symlink())

    @patch.object(sys, "platform", "linux")
    def test_linux_does_not_replace_destination_or_recurse_into_source(self):
        self.source.mkdir()
        original = self.source / "file"
        original.write_text("source")
        self.dest.write_text("keep")
        with self.assertRaises(FileExistsError):
            storage.clone(original, self.dest)
        self.assertEqual(self.dest.read_text(), "keep")
        with self.assertRaises(OSError) as error:
            storage.clone(self.source, self.source / "nested")
        self.assertEqual(error.exception.errno, errno.EINVAL)
        self.assertFalse((self.source / "nested").exists())

    @patch.object(sys, "platform", "linux")
    def test_linux_special_file_rejected(self):
        self.source.mkdir()
        os.mkfifo(self.source / "pipe")
        with self.assertRaises(OSError) as error:
            storage.clone(self.source, self.dest)
        self.assertEqual(error.exception.errno, errno.ENOTSUP)
        self.assertFalse(self.dest.exists())


if __name__ == "__main__":
    unittest.main()
