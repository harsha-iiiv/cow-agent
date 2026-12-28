"""Copy-on-write workspace creation and regular-file storage accounting."""

import ctypes
import errno
import os
import shutil
import stat
import struct
import sys
from contextlib import ExitStack
from pathlib import Path
from typing import Optional


_getattrlist = None
if sys.platform == "darwin":
    _libc = ctypes.CDLL(None, use_errno=True)
    _clonefile = _libc.clonefile
    _clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
    _clonefile.restype = ctypes.c_int
    _getattrlist = _libc.getattrlist
    _getattrlist.argtypes = [
        ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ulong,
    ]
    _getattrlist.restype = ctypes.c_int

if os.name == "posix":
    import fcntl

    # Python < 3.12 lacks FICLONE. Linux defines it as _IOW(0x94, 9, int).
    _legacy_ioctl = os.uname().machine.startswith(("alpha", "mips", "parisc", "ppc", "sparc"))
    _FICLONE = getattr(fcntl, "FICLONE", 0x80049409 if _legacy_ioctl else 0x40049409)


def clone(source: Path, destination: Path) -> None:
    """Create a new clone or raise OSError. Never substitute a byte copy."""
    if sys.platform == "darwin":
        # clonefile is atomic, including for directories. CLONE_NOFOLLOW = 1.
        if _clonefile(bytes(source), bytes(destination), 1):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), str(source), None, str(destination))
    elif sys.platform == "linux":
        mode = source.lstat().st_mode
        if stat.S_ISDIR(mode) and destination.parent.resolve().is_relative_to(source.resolve()):
            raise OSError(errno.EINVAL, "Clone destination inside source", str(destination))
        _clone_linux(source, destination, mode)
    else:
        raise OSError(errno.ENOTSUP, "Copy-on-write cloning requires macOS or Linux")


def remove_tree(destination: Path) -> None:
    """Remove a private clone, including read-only package directories."""
    try:
        shutil.rmtree(destination)
    except PermissionError:
        # Repair only directories in the clone. Never chmod files or link targets.
        for _, _, _, directory_fd in os.fwalk(destination, follow_symlinks=False):
            os.fchmod(directory_fd, 0o700)
        shutil.rmtree(destination)


def _reflink(source: Path, destination: Path, dst: int) -> None:
    with os.fdopen(dst, "wb"), os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as src:
        try:
            fcntl.ioctl(dst, _FICLONE, src.fileno())
        except OSError as error:
            raise OSError(error.errno, f"FICLONE failed: {error.strerror}",
                          str(source), None, str(destination)) from error


def _clone_linux(source: Path, destination: Path, mode: int) -> None:
    # Register rollback only after exclusive creation succeeds.
    with ExitStack() as rollback:
        if stat.S_ISDIR(mode):
            destination.mkdir(mode=0o700)
            rollback.callback(remove_tree, destination)
            with os.scandir(source) as entries:
                for entry in entries:
                    child_mode = entry.stat(follow_symlinks=False).st_mode
                    _clone_linux(Path(entry.path), destination / entry.name, child_mode)
        elif stat.S_ISLNK(mode):
            destination.symlink_to(os.readlink(source))
            rollback.callback(destination.unlink)
        elif stat.S_ISREG(mode):
            dst = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            rollback.callback(destination.unlink)
            _reflink(source, destination, dst)
        else:
            raise OSError(errno.ENOTSUP, "Cannot reflink special file", str(source))
        shutil.copystat(source, destination, follow_symlinks=False)
        rollback.pop_all()


# Darwin sys/attr.h: extended common attributes use the fork attribute bitmap.
_ATTR_CMN_RETURNED_ATTRS = 0x80000000
_ATTR_CMNEXT_PRIVATESIZE = 0x8
_FSOPT_NOFOLLOW = 0x1
_FSOPT_ATTR_CMN_EXTENDED = 0x20
_REQUEST = struct.pack("=HH5I", 5, 0, _ATTR_CMN_RETURNED_ATTRS, 0, 0, 0, _ATTR_CMNEXT_PRIVATESIZE)
_RESPONSE = struct.Struct("=I5Iq")  # length, attribute_set_t, off_t


def _private_size(path: Path) -> Optional[int]:
    if _getattrlist is None:
        return None
    buffer = ctypes.create_string_buffer(_RESPONSE.size)
    options = _FSOPT_NOFOLLOW | _FSOPT_ATTR_CMN_EXTENDED
    if _getattrlist(bytes(path), _REQUEST, buffer, len(buffer), options):
        error = ctypes.get_errno()
        if error in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOSYS):
            return None
        raise OSError(error, os.strerror(error), str(path))
    length, _, _, _, _, returned, size = _RESPONSE.unpack(buffer)
    if length != _RESPONSE.size or not returned & _ATTR_CMNEXT_PRIVATESIZE:
        return None
    return size


def _regular_files(path: Path):
    info = path.lstat()
    if stat.S_ISREG(info.st_mode):
        yield path, info
    elif stat.S_ISDIR(info.st_mode):
        pending = [path]
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        yield Path(entry.path), entry.stat(follow_symlinks=False)


def measure(path: Path) -> dict:
    """Sum regular files once per inode, without following symbolic links."""
    logical = allocated = count = 0
    private = 0 if _getattrlist is not None else None
    hardlinks = set()
    for file, info in _regular_files(path):
        if info.st_nlink > 1:
            identity = (info.st_dev, info.st_ino)
            if identity in hardlinks:
                continue
            hardlinks.add(identity)
        count += 1
        logical += info.st_size
        allocated += info.st_blocks * 512
        if private is not None:
            size = _private_size(file)
            private = None if size is None else private + size
    if count == 0 and private is not None and _private_size(path) is None:
        private = None
    return {
        "logical_bytes": logical,
        "allocated_bytes": allocated,
        "private_bytes": private,
        "file_count": count,
    }
