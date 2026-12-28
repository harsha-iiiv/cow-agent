![cow-agent — Copy-on-write workspaces for coding agents](https://raw.githubusercontent.com/harsha-iiiv/cow-agent/e90a05d4250d7fd292680c12c6ddfe419e41d336/docs/assets/cow-agent.png)

Run parallel coding agents in separate copy-on-write workspaces. Each task starts at the same Git commit and reuses prepared dependencies such as `node_modules`, `.venv` and Rust `target`. The filesystem shares data blocks until a task changes them.

After each task, cow-agent saves a Git patch, replays it against the starting commit and verifies the resulting tree before removing the workspace. A local SQLite journal supports retries and interrupted batch recovery.

**[Version 0.3.3](https://github.com/harsha-iiiv/cow-agent/releases/tag/v0.3.3)** queues writes to the SQLite journal when many workers finish together. In two replays of the 100-agent workload, all 100 tasks completed with matching patch digests and zero lock errors each time.

## Install

Use Python 3.9 or later, Git 2.31 or later and a filesystem that supports cloning. Supported setups include macOS on APFS and Linux on Btrfs or reflink-enabled XFS.

```sh
uv tool install cow-agent-cli
cow-agent --version
```

Alternatively, run `python -m pip install --upgrade cow-agent-cli` inside a virtual environment. For an existing uv installation, run `uv tool upgrade cow-agent-cli`. The core CLI uses the Python standard library.

## Try four tasks

From a Git repository with at least one commit, run four commands with two worker slots.

```sh
cow-agent -n 4 -j 2 -- sh -c 'echo "$AGENT_INDEX of $AGENT_COUNT" > "result-$AGENT_INDEX.txt"'
```

Use the directory printed after `Patches` as the value of `batch` below.

```sh
batch=/path/to/batch
cow-agent status "$batch"
cow-agent conflicts "$batch"
git apply --stat "$batch/1.patch"
git apply --check "$batch/1.patch"
git apply "$batch/1.patch"
```

Replace the shell command with your agent CLI. Each worker receives a one-based `AGENT_INDEX` and the total `AGENT_COUNT`. Commit task instructions first. Local source edits stay in your checkout. If the default output directory is on another volume, use `--output` with a directory outside the repository on the same volume.

**Run trusted commands.** Workers use your account permissions by default. Use `cow-agent --help` to explore policy controls, timeouts and disk limits.

## Optional MCP server

The stdio server requires Python 3.11 or later. Install the extra and configure a trusted MCP client to launch the second command.

```sh
uv tool install --python 3.12 --force 'cow-agent-cli[mcp]'
cow-agent mcp --repo /absolute/path/to/repo
```

## Measured APFS storage

In a v0.3.2 run, 100 coding agents wrote 100 Python tests. Their workspaces added **53.63 MiB** before cleanup. Replaying those edits in 100 Git worktrees added **156.12 MiB** with uv clone and **2,906.21 MiB** with pip. Each setup used 29 installed Python distributions on a dedicated APFS volume. The agents changed small test files and left dependencies intact. Rebuilding dependencies can increase disk use.

![All 100 coding sessions overlapped for 4.68 seconds, including client queue time](https://raw.githubusercontent.com/harsha-iiiv/cow-agent/928d9c1466fd54527f6107b2cfe6751ceeee5074/docs/assets/100-agent-timeline.png)

Nine workers in that run hit SQLite lock errors. The recovery command preserved all 100 patches, and all tests passed. That failure led to the journal fix in v0.3.3.

[Full results and methodology](https://github.com/harsha-iiiv/cow-agent#benchmarks) · [Raw measurements](https://github.com/harsha-iiiv/cow-agent/blob/928d9c1466fd54527f6107b2cfe6751ceeee5074/docs/benchmarks/agents-100-v0.3.2.json) · [Usage guides](https://github.com/harsha-iiiv/cow-agent/tree/main/docs)

## License

MIT
