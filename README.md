# cow-agent

Run a batch of coding agents from the same Git commit on macOS APFS or Linux with reflinks. Each command gets a private copy-on-write clone. When it finishes, cow-agent saves a binary-capable Git patch, replays it against the original commit, and checks that the resulting tree matches the agent's final files before removing the workspace.

## Install

Use Git 2.31+, Python 3.9+ and a volume with APFS or Linux FICLONE support. The core CLI uses the Python standard library. To install from this checkout with uv, run the following commands.

```sh
uv build
uv tool install ./dist/cow_agent-0.3.0-py3-none-any.whl
cow-agent --version
```

For signed packages, SBOM verification and Homebrew, follow the [release guide](docs/release.md).

## Try a batch

From a Git repository with at least one commit, run four tasks, two at a time.

```sh
cow-agent -n 4 -j 2 -- sh -c 'echo "$AGENT_INDEX of $AGENT_COUNT" > result.txt'
```

The launcher prints a batch directory containing the starting commit in `base` and patches named `1.patch` through `4.patch`. To review and apply one result from the source repository, substitute the printed directory below.

```sh
batch=/path/to/batch
git apply --stat "$batch/1.patch"
git apply --check "$batch/1.patch"
git apply "$batch/1.patch"
```

Each patch starts from the same commit. Review overlapping edits before combining results.

For a Codex batch, commit a `TASKS.md` file with one numbered task per agent, then run the following command with Codex CLI installed and authenticated.

```sh
cow-agent -n 100 -j 8 -- sh -c 'codex exec "Complete task $AGENT_INDEX from TASKS.md"'
```

## Options

| Option | Behavior |
| --- | --- |
| `-n`, `--count` | Total commands, default 1. Each receives a one-based `AGENT_INDEX` and the batch size in `AGENT_COUNT`. |
| `-j`, `--jobs` | Maximum simultaneous commands, default 8. Multi-command batches use closed stdin. Output streams share the terminal. |
| `--output DIR` | Parent for unique batch directories, default `~/.local/state/cow-agent`. Choose a path outside the repo on the same copy-on-write volume. |
| `--install` | Prepare dependencies once per batch using pnpm for `pnpm-lock.yaml` and uv for `uv.lock` at the repo root. Both use frozen lockfiles. |
| `--timeout SECONDS` | Limit each process, including setup commands. Zero disables the wall clock limit. |
| `--retries N` | Retry failed tasks up to ten times on fresh clones. The default is zero. Prior results are kept in `attempts/`. |
| `--min-free-mib N` | Pause when volume space falls below the reserve. Default 1024 MiB. |
| `--disk-budget-mib N` | Pause when the volume's free space falls by this many MiB since startup. Zero disables this check. |
| `--memory-per-job-mib N` | Estimate RAM per slot for adaptive scheduling. Default 512 MiB. |
| `--fixed-jobs` | Use the requested concurrency without automatic CPU and memory adjustments. |
| `--policy FILE` | Apply a host-managed execution, sandbox and resource policy. |
| `--retention-days N` | Recover and clean stale workspaces for this source at launch. Keep verified patches, snapshots and journals. |

## Recover a batch

Use the printed batch directory for inspection and recovery. The local SQLite journal records task attempts, exit codes, process IDs, usage, patch integrity and actor IDs. A command digest lets the runner check supplied arguments without saving the prompt. Keep the original source and Git objects available.

```sh
cow-agent history
cow-agent status "$batch"
cow-agent audit "$batch"
cow-agent recover "$batch"
cow-agent resume "$batch" -- sh -c 'echo "$AGENT_INDEX of $AGENT_COUNT" > result.txt'
```

Recovery requires an idle batch. It replays existing patches and exports recoverable workspaces before reclaiming them. Resume from the source repository with the original command. The runner keeps completed results, archives partial attempts and runs interrupted, cancelled or pending tasks at the original commit. Retrying can repeat external effects. The CLI returns 75 on disk pause and 124 for a timed-out task. The governor samples whole-volume pressure, including other applications. Writes can exceed a sampled threshold between checks. Use filesystem quotas for hard storage limits.

Preview cleanup with `cow-agent gc --older-than-days 7`. Add `--apply` to export stranded work and reclaim verified workspaces. Active leases and unverified edits are protected. Supply `--output` when using a custom state directory. Pre-0.3 patch folders still work with Git and are outside journal-based cleanup.

## Operate a fleet

| Task | Command and guide |
| --- | --- |
| Inspect APFS private bytes and Linux allocation | [`cow-agent storage PATH`](docs/storage.md) |
| Monitor jobs, token and cost reports, and Prometheus metrics | [`cow-agent dashboard`](docs/dashboard.md) |
| Check patch conflicts, snapshot and restore work | [`cow-agent conflicts BATCH`](docs/patches.md) |
| Limit commands, environment, CPU, memory, files and network | [Execution policies](docs/policy.md) |
| Dispatch across machines using SSH identities and worker roles | [`cow-agent remote`](docs/remote.md) |

## MCP server

The optional stdio server requires Python 3.11 or later. To include it in the CLI installation, build the wheel and install the `mcp` extra.

```sh
uv build
uv tool install --python 3.12 --force './dist/cow_agent-0.3.0-py3-none-any.whl[mcp]'
cow-agent mcp --help
```

An MCP client launches `cow-agent mcp --repo /absolute/path/to/repo` over standard input and output. Use the full executable path from `command -v cow-agent` for clients with a limited PATH. The default repository is the process working directory. Use `--output` to select a different parent for batches. Only connect trusted clients because commands run with your local permissions.

| Tool | Inputs and results |
| --- | --- |
| `cow_start_batch` | Pass `command` as an argument array. Optional `count` and `jobs` accept 1–100 and default to 1 and 8. Set `install` to true for lockfile preparation. Returns a `batch_id` immediately. |
| `cow_list_batches` | Lists persisted batches scoped to this output directory, source repository and policy. |
| `cow_batch_status` | Pass `batch_id` for state, exit code, output directory, available patch numbers, remaining workspaces and the last 8 KiB of combined output. |
| `cow_read_patch` | Pass `batch_id` and one-based `agent`. Read further pages with `offset` set to the returned `next_offset` until it is null. The exact patch is on disk at `path`. |
| `cow_cancel_batch` | Pass `batch_id` to stop pending tasks and request partial patches from running tasks. Check status until cancellation finishes. |

Sample arguments for `cow_start_batch`

```json
{
  "command": ["sh", "-c", "echo $AGENT_INDEX > result.txt"],
  "count": 4,
  "jobs": 2
}
```

Use `idempotency_key` for safe request retries and `detach: true` to let jobs continue after disconnect. Attached batches cancel on normal disconnect. Reconnected sessions can inspect persisted results. Cancellation requires the original launching connection. [MCP configuration and recovery](docs/mcp.md)

## Workspace and recovery

- The starting point is committed `HEAD`. Local edits and untracked source files stay in the source repo. The launcher reuses real directories named `node_modules`, `.venv`, `.next`, `.turbo`, `.vite`, `.cache` and Cargo `target` alongside tracked files. APFS shares file data until writes. Metadata, changes, and patches use additional disk space.
- By default, commands run as your user and inherit access to the host. Apply a policy before accepting less-trusted commands. Use trusted commands and repositories. Symlinks can point outside the workspace. Git history comes from the source object store, so keep the source repo available during the batch. Submodules start uninitialized.
- Each patch represents the final Git tree, including committed edits, staged and unstaged changes, and new non-ignored files. Commit history, ignored outputs, and empty directories are omitted. A zero-byte patch means there were no changes to export.
- A command that exits with an error still gets a patch. The batch returns the first nonzero status in task order. Ctrl-C requests cancellation and returns 130. If patch export or verification fails, inspect the retained `work-N` directory in the batch. A forced process kill can also leave temporary directories there.

This is an independent tool. For interactive workspace management and branch extraction, see [cow](https://github.com/joeinnes/cow). Its v0.1.10 Git patch command exports commits. cow-agent handles the batch lifecycle and includes unfinished edits in the final patch.

## Development

```sh
python3 -m unittest discover -v
uv run --no-project --python 3.12 --with mcp==2.4.1 python -m unittest tests.test_mcp -v
uv build
```

## License

[MIT](LICENSE)
