"""Session-scoped MCP tools for the existing local batch runner."""

import codecs
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
from contextlib import suppress
from pathlib import Path
from typing import Annotated, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from typing_extensions import NotRequired, TypedDict

from cow_agent import cli


AgentNumber = Annotated[int, Field(ge=1, le=100, strict=True)]
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
PATCH_CHUNK = 32 * 1024


class BatchStatus(TypedDict):
    batch_id: str
    state: Literal["running", "cancelling", "cancelled", "completed", "failed"]
    exit_code: int | None
    count: int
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


class Batch:
    """One CLI subprocess owns its signal handlers, worker pool and teardown."""

    def __init__(self, repo, output, command, count, jobs, install):
        self.count = count
        self.cancel_requested = False
        self.tail = b""
        self.root = Path(tempfile.mkdtemp(prefix="mcp-", dir=output))
        argv = [
            sys.executable, "-I", cli.__file__, "--output", str(self.root),
            "--count", str(count), "--jobs", str(jobs),
        ]
        if install:
            argv.append("--install")
        try:
            # Keep command output off the protocol stream, including during setup.
            self.process = subprocess.Popen(
                [*argv, "--", *command], cwd=repo, start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            )
        except (OSError, ValueError):
            self.root.rmdir()
            raise
        threading.Thread(target=self._drain, daemon=True).start()

    def _drain(self):
        with self.process.stdout as stream:
            while chunk := stream.read1(16384):
                self.tail = (self.tail + chunk)[-8192:]
        self.process.wait()

    def directory(self):
        # Each invocation creates exactly one batch in its private parent.
        if self.root.is_symlink():
            raise ToolError("Batch output was replaced")
        return next((p for p in self.root.glob("batch-*") if not p.is_symlink() and p.is_dir()), None)

    def cancel(self):
        if self.process.poll() is None and not self.cancel_requested:
            self.cancel_requested = True
            self.process.terminate()

    def status(self, details=False):
        code = self.process.poll()
        if code is None:
            state = "cancelling" if self.cancel_requested else "running"
        elif self.cancel_requested and code in (130, -signal.SIGTERM):
            state = "cancelled"
        else:
            state = "completed" if code == 0 else "failed"
        folder = self.directory()
        result = {
            "batch_id": self.root.name, "state": state, "exit_code": code,
            "count": self.count, "output": str(folder or self.root),
        }
        if details:
            files = {p.name for p in folder.iterdir()} if folder else set()
            result["patches"] = [n for n in range(1, self.count + 1) if f"{n}.patch" in files]
            result["workspaces"] = [n for n in range(1, self.count + 1) if f"work-{n}" in files]
            result["output_tail"] = self.tail.decode(errors="replace")
        return result

    def read_patch(self, agent, offset):
        folder = self.directory()
        if not folder or agent > self.count:
            raise ToolError("Patch unavailable. Check batch status for available patch numbers.")
        path = folder / f"{agent}.patch"
        try:
            # Only the final patch filename is addressable. Never follow a replaced link.
            with open(path, "rb", opener=open_patch) as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or offset > info.st_size:
                    raise ToolError("Expected a regular patch and a valid byte offset")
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


def serve(repo, output):
    server = MCPServer(
        "cow-agent", version=cli.version(), log_level="WARNING",
        instructions=f"Run trusted commands as the local user in APFS clones of {repo}. "
                     "Check batch status and read patches before applying any changes.",
    )
    batches = {}

    def lookup(batch_id):
        if batch_id not in batches:
            raise ToolError("Unknown batch ID. Use cow_list_batches for this session.")
        return batches[batch_id]

    @server.tool(annotations=ToolAnnotations(destructiveHint=True, openWorldHint=True))
    async def cow_start_batch(
        command: Annotated[list[str], Field(min_length=1)],
        count: AgentNumber = 1,
        jobs: AgentNumber = 8,
        install: bool = False,
    ) -> BatchStatus:
        """Start trusted local argv in clones of HEAD. Each run can incur agent costs.

        Pass an executable and separate arguments. AGENT_INDEX starts at 1.
        jobs limits parallelism. install prepares pnpm and uv lockfiles once.
        Returns immediately with a session batch_id for status or cancellation.
        """
        if not command[0].strip() or any("\0" in arg for arg in command):
            raise ToolError("Supply a nonempty executable and arguments without NUL bytes")
        try:
            batch = Batch(repo, output, command, count, jobs, install)
        except (OSError, ValueError) as error:
            raise ToolError(f"Could not start batch: {error}") from error
        batches[batch.root.name] = batch
        return batch.status()

    @server.tool(annotations=READ_ONLY)
    async def cow_list_batches() -> BatchList:
        """List this server session's batches and the configured source repository."""
        return {"repository": str(repo), "batches": [b.status() for b in batches.values()]}

    @server.tool(annotations=READ_ONLY)
    async def cow_batch_status(batch_id: str) -> BatchStatus:
        """Return state, exit code, patch numbers, remaining workspaces and 8 KiB of recent output."""
        return lookup(batch_id).status(details=True)

    @server.tool(annotations=READ_ONLY)
    async def cow_read_patch(
        batch_id: str, agent: AgentNumber, offset: Annotated[int, Field(ge=0, strict=True)] = 0,
    ) -> PatchPreview:
        """Preview up to 32 KiB of a verified patch by agent number. Continue at next_offset in bytes."""
        return lookup(batch_id).read_patch(agent, offset)

    @server.tool(annotations=ToolAnnotations(idempotentHint=True, destructiveHint=True, openWorldHint=False))
    async def cow_cancel_batch(batch_id: str) -> BatchStatus:
        """Request cancellation. Poll status until teardown and export of partial changes finish."""
        batch = lookup(batch_id)
        batch.cancel()
        return batch.status()

    try:
        server.run(transport="stdio")
    finally:
        for batch in batches.values():
            batch.cancel()
        for batch in batches.values():
            with suppress(subprocess.TimeoutExpired):
                batch.process.wait(timeout=8)
