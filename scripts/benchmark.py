"""Exercise the installed CLI with small real concurrent jobs and verified outputs."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time


def benchmark(executable, tasks, jobs, payload_mib):
    with tempfile.TemporaryDirectory(prefix="cow-benchmark-") as directory:
        root = Path(directory).resolve()
        source = root / "source"
        source.mkdir()
        output = root / "results"

        def git(*args):
            subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Benchmark",
                            "-c", "user.email=test@example.org", *args], cwd=source, check=True)

        git("init", "-q")
        (source / "main").write_text("base\n")
        git("add", "main")
        git("commit", "-qm", "Base")
        dependency = source / "node_modules/payload"
        dependency.parent.mkdir()
        with dependency.open("wb") as stream:
            for _ in range(payload_mib):
                stream.write(os.urandom(1024 * 1024))
        before = shutil.disk_usage(root).free
        started = time.monotonic()
        command = [
            executable, "--output", output, "-n", str(tasks), "-j", str(jobs), "--", "sh", "-ec",
            'test -s node_modules/payload && echo changed > node_modules/payload && echo "$AGENT_INDEX" > main',
        ]
        subprocess.run(command, cwd=source, check=True)
        elapsed = time.monotonic() - started
        batch, = output.glob("batch-*")
        if list(batch.glob("work-*")) or (batch / "seed").exists():
            raise ValueError("Workspace teardown failed")
        for index in range(1, tasks + 1):
            patch = batch / f"{index}.patch"
            content = patch.read_text()
            if f"+{index}\n" not in content or "node_modules" in content:
                raise ValueError(f"Unexpected patch for task {index}")
            git("apply", "--check", patch)
        if dependency.stat().st_size != payload_mib * 1024 * 1024 or (source / "main").read_text() != "base\n":
            raise ValueError("Source checkout changed")
        return {
            "tasks": tasks, "jobs": jobs, "payload_mib": payload_mib,
            "elapsed_seconds": round(elapsed, 3), "tasks_per_second": round(tasks / elapsed, 2),
            "patch_bytes": sum(p.stat().st_size for p in batch.glob("*.patch")),
            "volume_used_delta_bytes": before - shutil.disk_usage(root).free,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--executable", default="cow-agent")
    parser.add_argument("--tasks", type=int, default=8)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--payload-mib", type=int, default=8)
    args = parser.parse_args()
    if min(args.tasks, args.jobs, args.payload_mib) < 1:
        parser.error("All counts must be positive")
    print(json.dumps(benchmark(args.executable, args.tasks, args.jobs, args.payload_mib), indent=2))
