"""Durable batch state. A run directory owns its database, lease, events and patches."""
import fcntl
import hashlib
import json
import os
import sqlite3
import stat
import threading
import time
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path


SCHEMA = """
CREATE TABLE batch (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, base TEXT NOT NULL,
    created REAL NOT NULL, updated REAL NOT NULL, state TEXT NOT NULL, exit_code INTEGER,
    count INTEGER, jobs INTEGER, command_hash TEXT, options TEXT
);
CREATE TABLE tasks (
    number INTEGER PRIMARY KEY, state TEXT NOT NULL, attempt INTEGER DEFAULT 0,
    started REAL, finished REAL, exit_code INTEGER, pid INTEGER, tree TEXT, patch_digest TEXT,
    provider TEXT, input_tokens INTEGER, output_tokens INTEGER, cost_usd REAL
);
CREATE TABLE events (
    seq INTEGER PRIMARY KEY, at REAL, actor INTEGER, number INTEGER, event TEXT, details TEXT
);
PRAGMA user_version = 1;
"""
ACTIVE = {"preparing", "running", "recovering"}


def fingerprint(command):
    # Resume checks the caller's supplied arguments. Never store prompts or credentials.
    return hashlib.sha256(json.dumps(command, ensure_ascii=True).encode()).hexdigest()


def digest(stream, *, copy_to=None):
    checksum = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        checksum.update(block)
        if copy_to is not None:
            copy_to.write(block)
    return checksum.hexdigest()


def regular(path):
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
    finally:
        os.close(parent)
    stream = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        stream.close()
        raise ValueError(f"Expected a regular file at {path}")
    return stream


def copy_patch(path, target, expected_digest):
    # Verify the exact bytes that Git will replay, even if the original is replaced.
    with regular(path) as src, target.open("xb") as dst:
        actual = digest(src, copy_to=dst)
    if expected_digest is not None and actual != expected_digest:
        raise ValueError(f"{path} differs from its recorded patch digest")


@contextmanager
def lease(folder, create=False):
    flags = os.O_RDONLY | os.O_NOFOLLOW
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(folder / "jobs.lock", flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def busy(folder):
    try:
        with lease(folder):
            return False
    except BlockingIOError:
        return True


class Journal:
    def __init__(self, folder):
        self.folder = folder
        self.path = folder / "jobs.db"
        self._writer = threading.Lock()

    @contextmanager
    def connect(self, *, create=False, write=False):
        if self.path.is_symlink() or self.folder.resolve() != self.folder:
            raise ValueError("Refusing linked batch state")
        if create:
            self.path.touch(mode=0o600, exist_ok=False)
        writing = write or create
        mode = "rw" if writing else "ro"
        uri = f"{self.path.as_uri()}?mode={mode}"
        # Queue sibling writers before SQLite starts its cross-process busy timeout.
        guard = self._writer if writing else nullcontext()
        with guard, closing(sqlite3.connect(uri, uri=True, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            if create:
                db.executescript(SCHEMA)
            elif db.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise ValueError("Unsupported batch database version")
            db.execute("BEGIN IMMEDIATE" if writing else "BEGIN")
            yield db

    @staticmethod
    def event(db, event, number=None, **details):
        now = time.time()
        db.execute("UPDATE batch SET updated=?", (now,))
        db.execute("INSERT INTO events(at,actor,number,event,details) VALUES(?,?,?,?,?)",
                   (now, os.getuid(), number, event, json.dumps(details)))

    def create(self, source, base, args):
        now = time.time()
        options = {key: getattr(args, key) for key in (
            "install", "index_offset", "total_count", "timeout", "retries",
            "min_free_mib", "memory_per_job_mib", "adaptive", "mcp_worker", "disk_budget_mib",
        )}
        options["remote"] = getattr(args, "remote", False)
        options["policy"] = str(args.policy.resolve()) if args.policy else None
        with self.connect(create=True) as db:
            db.execute("INSERT INTO batch VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (self.folder.name, str(source), base, now, now, "preparing", None,
                        args.count, args.jobs, fingerprint(args.command), json.dumps(options)))
            db.executemany("INSERT INTO tasks(number,state) VALUES(?, 'pending')",
                           ((i,) for i in range(1, args.count + 1)))
            self.event(db, "created", count=args.count, jobs=args.jobs, base=base,
                       origin="mcp" if args.mcp_worker else "cli")

    def batch(self, state, code=None):
        with self.connect(write=True) as db:
            db.execute("UPDATE batch SET state=?, exit_code=?", (state, code))
            self.event(db, state, exit_code=code)

    def log(self, event, **details):
        with self.connect(write=True) as db:
            self.event(db, event, **details)

    def task(self, number, state, *, attempt=None, code=None, pid=None, tree=None, usage=None):
        fields = {"state": state, "exit_code": code, "pid": pid}
        if state == "starting":
            fields.update(attempt=attempt, tree=None, patch_digest=None, started=None, finished=None,
                          input_tokens=None, output_tokens=None, provider=None, cost_usd=None)
        elif state == "running":
            fields.update(started=time.time(), finished=None, attempt=attempt)
        else:
            fields["finished"] = time.time()
        if tree is not None:
            fields["tree"] = tree
            with regular(self.folder / f"{number}.patch") as stream:
                fields["patch_digest"] = digest(stream)
        for key in ("provider", "input_tokens", "output_tokens", "cost_usd"):
            if usage and key in usage:
                fields[key] = usage[key]
        with self.connect(write=True) as db:
            assignments = ", ".join(f"{k}=?" for k in fields)
            db.execute(f"UPDATE tasks SET {assignments} WHERE number=?", (*fields.values(), number))
            self.event(db, state, number, attempt=attempt, exit_code=code, pid=pid, tree=tree, usage=usage)

    def read(self, private=False):
        with self.connect() as db:
            row = db.execute("SELECT * FROM batch").fetchone()
            if row is None:
                raise ValueError("Batch journal initialization was interrupted")
            batch = dict(row)
            if batch["id"] != self.folder.name:
                raise ValueError("Batch name does not match its journal")
            batch["tasks"] = [dict(row) for row in db.execute("SELECT * FROM tasks ORDER BY number")]
        batch["path"] = str(self.folder)
        if private:
            batch["options"] = json.loads(batch["options"])
        else:
            del batch["command_hash"], batch["options"]
        return batch

    def events(self):
        with self.connect() as db:
            return [dict(row, details=json.loads(row["details"]))
                    for row in db.execute("SELECT * FROM events ORDER BY seq")]


def describe(batch):
    batch = Path(batch).absolute()
    info = Journal(batch).read()
    if info["state"] in ACTIVE:
        info["state"] = "running" if busy(batch) else "interrupted"
    return info


def directories(root):
    root = Path(root).expanduser().resolve()
    for pattern in ("batch-*/jobs.db", "mcp-*/batch-*/jobs.db", "remote-*/jobs.db",
                    "worker-*/batch-*/jobs.db"):
        for path in root.glob(pattern):
            if path.resolve() == path and path.is_file():
                yield path.parent


def list_batches(root):
    results = []
    for folder in directories(root):
        try:
            results.append(describe(folder))
        except (OSError, sqlite3.Error, TypeError, ValueError):
            # A concurrent creator or collector may own a partially visible directory.
            continue
    return sorted(results, key=lambda row: row["created"], reverse=True)
