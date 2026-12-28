# Copy-on-write storage

Use Python 3.9 or later. Both operations use the standard library.

```python
from pathlib import Path
from cow_agent.storage import clone, measure

seed = Path("seed")
work = Path("work-1")
clone(seed, work)
print(measure(work))
```

## Cloning

Choose a fresh destination outside the source tree, with an existing parent on the same filesystem. A failed clone raises `OSError`. Existing destinations are protected by exclusive creation. There is no full-copy fallback.

- On macOS, `clonefile(CLONE_NOFOLLOW)` clones a file, symlink or tree in one call. APFS preserves regular-file modes and modification times subject to native ownership and permission rules. Creating children can update directory modification times.
- On Linux, each regular file needs `FICLONE` support, available on filesystems such as Btrfs and reflink-enabled XFS. The walker recreates directories and symlinks, including dangling links. It restores modes, timestamps and supported extended attributes with `shutil.copystat` after populating each entry. New entries use the caller's ownership rules. Each hard-linked filename gets an independent reflink.
- Linux rejects special files such as FIFOs and sockets. If a step fails, the walker removes entries it created. The tree is visible during construction, so wait for `clone` to return before starting work. A forced process kill can leave a partial tree.

Symlinks retain their original target text. An absolute link or a relative link containing `..` can still lead outside the workspace.

## Measuring

`measure(path)` accepts one file or a directory tree. It counts regular files once per device and inode, skips symlinks and special files, and excludes directory metadata. A scan observes files as it visits them. For reproducible results, measure while writes are paused.

| Field | Meaning |
| --- | --- |
| `file_count` | Number of distinct regular files. |
| `logical_bytes` | Sum of file lengths, including holes in sparse files. |
| `allocated_bytes` | Sum of `st_blocks × 512`. Clones can each report blocks shared with other files. |
| `private_bytes` | Sum of APFS `ATTR_CMNEXT_PRIVATESIZE` values from `getattrlist`. Linux and unsupported volumes return `None` (JSON `null`). If any file lacks the attribute, the whole total is unavailable. |

A fresh APFS clone can report zero private bytes while retaining the source's logical and allocated sizes. Writes can make entire allocation units private. Snapshots and other clones can retain blocks, so deleting a workspace may free a different amount than the sum of its file measurements.

## Testing a volume

Run `python3 -B -m unittest tests.test_storage -v` from the checkout. Set `TMPDIR` to a writable directory on the filesystem under test. The native clone tests probe that volume and skip when it lacks clone support. The Linux descriptor and rollback tests also run on macOS with a simulated ioctl.
