"""Stdio MCP tools with durable request IDs and session-owned subprocesses."""

import codecs
import json
import os
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from typing_extensions import NotRequired, TypedDict

from cow_agent import cli, history
from cow_agent.policy import load_policy


AgentNumber = Annotated[int, Field(ge=1, le=100, strict=True)]
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
PATCH_CHUNK = 32 * 1024


class BatchStatus(TypedDict):
    batch_id: str
    state: Literal["running", "cancelling", "cancelled", "completed", "failed", "interrupted", "paused"]
    exit_code: int | None
    count: int
    detach: bool
    output: str
    patches: NotRequired[list[int]]
    workspaces: NotRequired[list[int]]
    output_tail: NotRequired[str]


class BatchList(TypedDict):
    repository: str
    batches: list[BatchStatus]


class PatchPreview(TypedDict):
    path: str
    size: int
    offset: int
    next_offset: int | None
    text: str


def require_private(path, kind):
    info = path.lstat()
    if not kind(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Expected private, user-owned MCP state")


def open_registry(output):
    directory = output / ".mcp"
    directory.mkdir(mode=0o700, exist_ok=True)
    require_private(directory, stat.S_ISDIR)
    path = directory / "batches.db"
    with suppress(FileExistsError):
        path.touch(mode=0o600, exist_ok=False)
    require_private(path, stat.S_ISREG)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA synchronous=FULL")
    db.execute("""
        CREATE TABLE IF NOT EXISTS requests (
            id TEXT PRIMARY KEY, scope TEXT NOT NULL, key_hash TEXT, request_hash TEXT NOT NULL,
            count INTEGER NOT NULL, detach INTEGER NOT NULL, exit_code INTEGER,
            UNIQUE(scope, key_hash)
        )
    """)
    return db


class Batch:
    """Only the launching server ever has a process handle."""

    def __init__(self, repo, root, count, detach, exit_code=None):
        self.repo = repo
        self.root = root
        self.count = count
        self.detach = detach
        self.exit_code = exit_code
        self.process = None
        self.cancel_requested = False
        self.lock = threading.Lock()
        self.tail = b""

    def launch(self, argv, lease, capture):
        # An inherited lease covers the interval before the CLI creates jobs.db.
        # Detached jobs must have no pipe back to a server that may disconnect.
        self.process = subprocess.Popen(
            [sys.executable, "-I", str(Path(cli.__file__).resolve()), "--output", str(self.root), *argv],
            cwd=self.repo, start_new_session=True, pass_fds=(lease,),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
        threading.Thread(target=self._drain, daemon=True).start()

    def _drain(self):
        if self.process.stdout is not None:
            with self.process.stdout as stream:
                while chunk := stream.read1(16384):
                    self.tail = (self.tail + chunk)[-8192:]
        while self.poll() is None:
            time.sleep(0.1)

    def poll(self):
        # Serialize reaping with signalling, so a child PID cannot be reused
        # between the liveness check and terminate().
        with self.lock:
            return self.process.poll()

    def cancel(self):
        with self.lock:
            if self.process.poll() is None and not self.cancel_requested:
                self.cancel_requested = True
                self.process.terminate()

    def journal(self):
        require_private(self.root, stat.S_ISDIR)
        folders = list(self.root.glob("batch-*"))
        if not folders:
            return None, None
        if len(folders) != 1:
            raise ToolError("Ambiguous batch output")
        folder = folders[0]
        require_private(folder, stat.S_ISDIR)
        try:
            info = history.describe(folder)
        except (OSError, sqlite3.Error, TypeError, ValueError):
            # The worker can be between mkdir and its first journal commit.
            return None, None
        if info["source"] != str(self.repo):
            raise ToolError("Batch repository mismatch")
        return folder, info

    def status(self, details=False):
        folder, info = self.journal()
        code = self.poll() if self.process else self.exit_code
        if self.process and code is None and not (info and info["state"] == "paused"):
            state = "cancelling" if self.cancel_requested else "running"
        elif info:
            state, code = info["state"], info["exit_code"]
        elif code in (130, -signal.SIGTERM):
            state = "cancelled"
        elif code is not None:
            state = "completed" if code == 0 else "failed"
        else:
            state = "running" if history.busy(self.root) else "interrupted"
        result = {
            "batch_id": self.root.name, "state": state, "exit_code": code,
            "count": self.count, "detach": self.detach, "output": str(folder or self.root),
        }
        if details:
            files = {p.name for p in folder.iterdir() if not p.is_symlink()} if folder else set()
            result["patches"] = [
                task["number"] for task in (info or {}).get("tasks", [])
                if task["patch_digest"] and f"{task['number']}.patch" in files
            ]
            result["workspaces"] = [n for n in range(1, self.count + 1) if f"work-{n}" in files]
            if self.process and self.process.stdout is not None:
                result["output_tail"] = self.tail.decode(errors="replace")
        return result

    def read_patch(self, agent, offset):
        folder, record = self.journal()
        if not folder or agent > self.count:
            raise ToolError("Patch unavailable. Check batch status for available patch numbers.")
        path = folder / f"{agent}.patch"
        try:
            # Only the final patch filename is addressable. Never follow a replaced link.
            with open(path, "rb", opener=open_patch) as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or offset > info.st_size:
                    raise ToolError("Expected a regular patch and a valid byte offset")
                if history.digest(stream) != record["tasks"][agent - 1]["patch_digest"]:
                    raise ToolError("Patch differs from the verified result")
                stream.seek(offset)
                data = stream.read(PATCH_CHUNK)
        except OSError as error:
            raise ToolError("Patch unavailable. Check batch status for available patch numbers.") from error
        # Leave any incomplete UTF-8 character for the start of the next page.
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        text = decoder.decode(data, final=offset + len(data) >= info.st_size)
        buffered, _ = decoder.getstate()
        end = offset + len(data) - len(buffered)
        return {
            "path": str(path), "size": info.st_size, "offset": offset,
            "next_offset": end if end < info.st_size else None,
            "text": text,
        }


def open_patch(path, flags):
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def serve(repo: Path, output: Path, policy_path: Path | None = None):
    server = MCPServer(
        "cow-agent", version=cli.version(), log_level="WARNING",
        instructions=f"Run approved commands as the local user in copy-on-write clones of {repo}. "
                     "Check batch status and read patches before applying any changes.",
    )
    if policy_path is not None:
        policy_path = policy_path.expanduser().absolute()
    policy = load_policy(repo, policy_path)
    if policy.enabled and policy_path is None:
        # Make the default explicit so a missing file fails closed in the worker.
        policy_path = Path.home() / ".config/cow-agent/policy.json"
    rule = json.dumps(asdict(policy), sort_keys=True, default=str)
    scope = history.fingerprint([str(repo), str(policy_path), rule])
    db = open_registry(output)
    owned = {}

    def check_policy():
        if load_policy(repo, policy_path) != policy:
            raise ToolError("Execution policy changed. Reconnect to use the current policy.")

    def restore(row):
        batch_id = row["id"]
        if not re.fullmatch(r"mcp-[a-z0-9_]+", batch_id):
            raise ToolError("Invalid batch record")
        if batch_id in owned:
            return owned[batch_id]
        return Batch(repo, output / batch_id, row["count"], bool(row["detach"]), row["exit_code"])

    def lookup(batch_id):
        check_policy()
        row = db.execute("SELECT * FROM requests WHERE scope=? AND id=?", (scope, batch_id)).fetchone()
        if row is None:
            raise ToolError("Unknown batch ID. Use cow_list_batches.")
        return restore(row)

    def start(argv, count, detach, key):
        request_hash = history.fingerprint([argv, detach])
        key_hash = history.fingerprint(key) if key is not None else None
        with db:
            # Serialize claims across stdio processes and commit before spawning.
            # A crash in the launch window leaves a recoverable interrupted ID.
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM requests WHERE scope=? AND key_hash=?",
                             (scope, key_hash)).fetchone()
            if row:
                if row["request_hash"] != request_hash:
                    raise ToolError("Idempotency key already used with different arguments")
                return restore(row)
            root = Path(tempfile.mkdtemp(prefix="mcp-", dir=output))
            batch = Batch(repo, root, count, detach)
            with history.lease(root, create=True) as lease:
                db.execute("INSERT INTO requests(id,scope,key_hash,request_hash,count,detach) "
                           "VALUES(?,?,?,?,?,?)", (root.name, scope, key_hash, request_hash, count, detach))
                db.commit()
                try:
                    batch.launch(argv, lease, capture=not (detach or policy.enabled))
                except (OSError, ValueError):
                    db.execute("UPDATE requests SET exit_code=1 WHERE id=?", (root.name,))
                    db.commit()
                    raise
                owned[root.name] = batch
                return batch

    @server.tool(annotations=ToolAnnotations(destructiveHint=True, openWorldHint=True))
    async def cow_start_batch(
        command: Annotated[list[str], Field(min_length=1)],
        count: AgentNumber = 1,
        jobs: AgentNumber = 8,
        install: bool = False,
        detach: Annotated[bool, Field(strict=True)] = False,
        idempotency_key: Annotated[str, Field(min_length=1, max_length=256)] | None = None,
        timeout: Annotated[float, Field(ge=0, strict=True, allow_inf_nan=False)] | None = None,
        retries: Annotated[int, Field(ge=0, le=10, strict=True)] = 0,
        min_free_mib: Annotated[int, Field(ge=0, strict=True)] | None = None,
    ) -> BatchStatus:
        """Start approved local argv in clones of HEAD. Each run can incur agent costs.

        Pass an executable and separate arguments. AGENT_INDEX starts at 1.
        jobs limits parallelism. install prepares pnpm and uv lockfiles once.
        Set detach to survive disconnect. Retry identical requests with the same
        idempotency_key to retrieve the original batch. timeout is in seconds.
        """
        if not command[0].strip() or any("\0" in arg for arg in command):
            raise ToolError("Supply a nonempty executable and arguments without NUL bytes")
        if idempotency_key is not None and not idempotency_key.strip():
            raise ToolError("Supply a nonempty idempotency key")
        check_policy()
        try:
            policy.authorize(command, install=install, mcp=True)
        except ValueError as error:
            raise ToolError(str(error)) from error
        argv = ["--mcp-worker", "--count", str(count), "--jobs", str(jobs), "--retries", str(retries)]
        if install:
            argv.append("--install")
        if policy_path is not None:
            argv.extend(["--policy", str(policy_path)])
        if timeout is not None:
            argv.extend(["--timeout", str(timeout)])
        if min_free_mib is not None:
            argv.extend(["--min-free-mib", str(min_free_mib)])
        try:
            return start([*argv, "--", *command], count, detach, idempotency_key).status()
        except (OSError, ValueError, sqlite3.Error) as error:
            raise ToolError("Could not start batch. Check MCP state and worker installation.") from error

    @server.tool(annotations=READ_ONLY)
    async def cow_list_batches() -> BatchList:
        """List batches for this output directory, repository and execution policy."""
        check_policy()
        batches = []
        rows = db.execute("SELECT * FROM requests WHERE scope=? ORDER BY rowid", (scope,)).fetchall()
        for row in rows:
            try:
                batches.append(restore(row).status())
            except (OSError, ValueError, ToolError):
                # A missing or replaced directory must not hide unrelated batches.
                continue
        return {"repository": str(repo), "batches": batches}

    @server.tool(annotations=READ_ONLY)
    async def cow_batch_status(batch_id: str) -> BatchStatus:
        """Return state, exit code, patches, workspaces and recent output if available."""
        return lookup(batch_id).status(details=True)

    @server.tool(annotations=READ_ONLY)
    async def cow_read_patch(
        batch_id: str, agent: AgentNumber, offset: Annotated[int, Field(ge=0, strict=True)] = 0,
    ) -> PatchPreview:
        """Preview up to 32 KiB of a verified patch by agent number. Continue at next_offset in bytes."""
        return lookup(batch_id).read_patch(agent, offset)

    @server.tool(annotations=ToolAnnotations(idempotentHint=True, destructiveHint=True, openWorldHint=False))
    async def cow_cancel_batch(batch_id: str) -> BatchStatus:
        """Request cancellation of a job launched by this connection. Poll until teardown finishes."""
        batch = lookup(batch_id)
        if batch.process is None:
            raise ToolError("Only the launching session can cancel a batch")
        batch.cancel()
        return batch.status()

    try:
        server.run(transport="stdio")
    finally:
        for batch in owned.values():
            if not batch.detach:
                batch.cancel()
        finished = []
        for batch in owned.values():
            if not batch.detach:
                with suppress(subprocess.TimeoutExpired):
                    batch.process.wait(timeout=8)
            code = batch.poll()
            if code is not None:
                finished.append((code, batch.root.name))
        db.executemany("UPDATE requests SET exit_code=? WHERE id=?", finished)
        db.commit()
        db.close()
