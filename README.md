# ![cow-agent — Copy-on-write workspaces for coding agents](docs/assets/cow-agent.png)

<p align="center">
  <a href="#agent-skill">Agent skill</a> &nbsp; · &nbsp;
  <a href="#install"><strong>Install</strong></a> &nbsp; · &nbsp;
  <a href="#quickstart">Quickstart</a> &nbsp; · &nbsp;
  <a href="#benchmarks">Benchmarks</a> &nbsp; · &nbsp;
  <a href="#mcp-server">MCP</a> &nbsp; · &nbsp;
  <a href="docs/dashboard.md">Dashboard</a> &nbsp; · &nbsp;
  <a href="https://pypi.org/project/cow-agent-cli/">PyPI</a> &nbsp; · &nbsp;
  <a href="https://github.com/harsha-iiiv/cow-agent/releases/tag/v0.3.3">v0.3.3</a> &nbsp; · &nbsp;
  <a href="LICENSE">MIT</a>
</p>

Run parallel coding agents from one Git commit. Each gets a private workspace with your prepared dependencies. **cow-agent saves one patch per task**, replays it against the starting commit, and checks that the resulting Git tree matches the agent's final files before cleaning up.

> **100 coding agents added 53.63 MiB** of workspace data on a MacBook. Replaying their edits in 100 Git worktrees added 156.12 MiB with uv clone and 2,906.21 MiB with pip. [See the benchmark and recovery results](#benchmarks).

## What’s new in v0.3.3

When many workers finish together, cow-agent now queues their writes to the batch’s SQLite journal. Workers can still run in parallel. In two replays of the [100-agent workload](#benchmarks), every task completed with its original patch digest, zero lock errors and zero leftover workspaces.

<details>
<summary><strong>Previous release · v0.3.2</strong></summary>

- **Cleanup** now handles read-only dependency directories during retries and teardown while preserving source permissions.
- **Patch verification** checks the recorded SHA-256 digest during recovery, restore, conflict checks and remote transfers. New snapshots also record a digest. Older snapshots still use Git tree verification.
- **Recovery** verifies archived patches after an interrupted retry. Garbage collection reports incomplete journals and continues checking other batches.
- **Releases** use PyPI Trusted Publishing. GitHub Actions verifies the signed distributions and checks the source archive for POSIX pax headers.

</details>

## Agent skill

Ask your coding assistant to run tasks in separate workspaces and show you the patches. You’ll need a Git repository with a commit, a [supported filesystem](#install), and either [uv](https://docs.astral.sh/uv/) or cow-agent v0.3.3 or later. The skill can run the CLI on demand through `uvx`.

**1. Add the skill.** With Node.js installed, run this once for your user account. Select your assistant if prompted.

```sh
npx skills add harsha-iiiv/cow-agent --skill cow-agent -g
```

For a specific client, append `-a codex`, `-a claude-code`, `-a gemini-cli` or `-a cursor`. To share the skill with one project, replace `-g` with `--project` and run the command in that repository.

**2. Try it in a new chat.** In Codex, paste this prompt. For Claude Code, start with `/cow-agent`. Other clients can use the skill name in plain language.

> $cow-agent Run the two-worker demo here. Show me both patches and check whether they apply together. Leave my checkout untouched.

The demo uses two shell workers, so it requires no additional model calls. Expect two small patches, one for `cow-demo-1.txt` and one for `cow-demo-2.txt`, plus the directory where you can review them.

**3. Give it real work.** With Codex CLI installed and signed in, try this in a trusted repository.

> $cow-agent Run two Codex workers in parallel. Have one write overview.md and the other write testing.md. Show me both patches and check for conflicts. Leave them unapplied.

Workers start from committed `HEAD` and use your local permissions by default. The skill uses your assistant’s terminal. [Read the skill](skills/cow-agent/SKILL.md) · [MCP setup](#mcp-server)

<details>
<summary><strong>Use a single instruction with an assistant that reads AGENTS.md</strong></summary>

With the [CLI installed](#install), add this paragraph to your project instructions if you want a lightweight alternative to installing the skill.

> When I ask for cow-agent, run independent tasks from committed HEAD using `cow-agent -n COUNT -j SLOTS -- COMMAND`. Use the one-based `AGENT_INDEX` to assign different tasks. Report the printed batch directory, inspect `cow-agent status` and `cow-agent conflicts`, and check the selected patches together with `git apply --check`. Apply changes only when requested.

</details>

## Install

Install [cow-agent-cli from PyPI](https://pypi.org/project/cow-agent-cli/) with [uv](https://docs.astral.sh/uv/). The executable is `cow-agent`.

```sh
uv tool install cow-agent-cli
cow-agent --version
```

Already installed with uv? Run `uv tool upgrade cow-agent-cli`. For pip installations, run `python -m pip install --upgrade cow-agent-cli` in your virtual environment.

| Requirement | Supported setup |
| --- | --- |
| Filesystem | macOS APFS or Linux with `FICLONE` support, such as Btrfs or reflink-enabled XFS |
| Git | 2.31+ with at least one commit in the source repo |
| Python | 3.9+ for the standard-library CLI · 3.11+ for the optional [MCP server](#mcp-server) |

<details>
<summary><strong>Install with pip, from source, or with Homebrew</strong></summary>

In an activated virtual environment, install with pip.

```sh
python -m pip install cow-agent-cli
```

From a checkout of this repository, build and install locally.

```sh
uv tool install .
```

The [signed v0.3.3 GitHub release](https://github.com/harsha-iiiv/cow-agent/releases/tag/v0.3.3) includes a [wheel](https://github.com/harsha-iiiv/cow-agent/releases/download/v0.3.3/cow_agent_cli-0.3.3-py3-none-any.whl), [source archive](https://github.com/harsha-iiiv/cow-agent/releases/download/v0.3.3/cow_agent_cli-0.3.3.tar.gz), Homebrew formula, software bill of materials, provenance and signed checksums. [Verification](docs/release.md#download-and-verify) · [Homebrew instructions](docs/release.md#install)

</details>

## Quickstart

From the Git repository you want to work on, run four independent commands with two worker slots.

```sh
cow-agent -n 4 -j 2 -- sh -c 'echo "$AGENT_INDEX of $AGENT_COUNT" > "result-$AGENT_INDEX.txt"'
```

Each command writes a different file, from `result-1.txt` to `result-4.txt`. The printed batch directory contains the starting commit in `base`, a SQLite journal in `jobs.db`, and four patches. Set `batch` to the path printed after `Patches`, then inspect and apply one result.

```sh
batch=/path/to/batch
cow-agent status "$batch"
cow-agent conflicts "$batch"
git apply --stat "$batch/1.patch"
git apply --check "$batch/1.patch"
git apply "$batch/1.patch"
```

### Run coding agents

With Codex CLI installed and authenticated, pass independent prompts as arguments. The one-based `AGENT_INDEX` selects a different prompt in each workspace.

```sh
cow-agent -n 2 -j 2 -- sh -ec '
  shift "$((AGENT_INDEX - 1))"
  exec codex exec --ephemeral --sandbox workspace-write --no-subagents -- "${1}"
' worker \
  'Write only overview.md with a short overview of this repository.' \
  'Write only testing.md with instructions for running the project tests.'
```

Open `cow-agent dashboard` in another terminal to follow progress. The [usage guide](docs/dashboard.md#usage-reports) covers Codex, Claude Code, Gemini CLI, and custom commands.

> [!IMPORTANT]
> Commands run with your user permissions by default. For managed workers, use a [host-owned policy](docs/policy.md) to restrict commands, environment variables, filesystem access, network access, CPU and memory.

## Benchmarks

### 100 coding agents on APFS

On an 18 GiB Apple silicon MacBook, 100 agents each wrote a Python regression test for cow-agent’s usage parser. All 100 workspaces were ready in **4.81 seconds**. The agents produced **100 patches** that applied together, and all 100 tests passed.

![Active coding sessions over 72.68 seconds. All 100 overlapped for 4.68 seconds. Seventy finished within 20 seconds and 30 were still active at 60 seconds.](docs/assets/100-agent-timeline.png)

| Setup | Disk growth after edits | Saved with cow-agent | Reduction |
| :--- | ---: | ---: | ---: |
| Git worktrees + pip | 2,906.21 MiB | 2,852.58 MiB | 98.15% |
| Git worktrees + uv `clone` | 156.12 MiB | 102.48 MiB | 65.65% |
| **cow-agent v0.3.2** | **53.63 MiB** | — | — |

**On v0.3.2**, nine workers hit SQLite lock errors while recording their results. The batch exited with code 1. Running `cow-agent recover` took 8.06 seconds, preserved every patch byte for byte and removed all nine remaining workspaces.

**With the v0.3.3 fix**, we replayed the generated files and usage records twice without calling the models again. Each replay completed **100/100 tasks** and verified every patch. Export and cleanup took 50.76 seconds and 68.87 seconds respectively.

<details>
<summary><strong>Session timings, test quality and measurement method</strong></summary>

| Model | Sessions | Median | 95th percentile |
| --- | ---: | ---: | ---: |
| GPT-6.2 Sol | 40 | 8.15 s | 67.97 s |
| GPT-6.3 Astra | 40 | 10.48 s | 69.84 s |
| Gemini Helium | 20 | 10.12 s | 14.94 s |
| **All agents** | **100** | **9.95 s** | **68.88 s** |

The controller ran 80 ephemeral threads in one Codex app server and 20 Gemini CLI sessions, each in its own workspace. Timings cover Codex turns and Gemini client lifetimes, including queue time. Their session intervals overlapped for 4.68 seconds. The full batch took 123.96 seconds including synchronization, measurement and teardown. Recovery ran separately.

Each agent received one of 100 inputs covering 20 parser cases. Changing the parser’s provider, input count and output count independently triggered all 300 expected assertion failures.

We ran each setup once on a dedicated 5 GiB APFS volume at the [v0.3.2 commit](https://github.com/harsha-iiiv/cow-agent/tree/333e17c0b601f77551c9f7f01b1c7af064b8e5c3). Each baseline included the source checkout, a prepared Python environment and a warm uv cache. The Git comparisons installed the same 29 packages offline in each worktree and replayed the agents’ edits and usage records. Workers wrote small files and left dependencies intact.

The table shows physical volume growth before teardown, including cow-agent’s seed and journal. Model logs, package downloads and the benchmark controller lived outside the volume. After recovery the volume held 1.31 MiB more than at the start. [Raw timings, disk readings and patch digests](docs/benchmarks/agents-100-v0.3.2.json)

</details>

### Four coding agents on APFS

Two GPT-6.2 Sol and two GPT-6.3 Astra sessions wrote regression tests for cow-agent itself. All four were active together for **23.24 seconds** within a **30.73-second** coding window. Their four patches applied together with **zero conflicts** and **five passing tests**.

![Timeline of the four Codex CLI processes. Usage parser, 30.71 seconds. Disk governor, 23.24 seconds. Retry journal, 29.50 seconds. MCP verification, 27.55 seconds.](docs/assets/agent-timeline.png)

**Extra physical disk space across all four workspaces**, measured after edits and tests, before cleanup.

| Setup | Added disk | Space saved by cow-agent | Reduction |
| :--- | ---: | ---: | ---: |
| Git worktrees + pip | 115.21 MiB | 112.85 MiB | 97.9% |
| Git worktrees + uv `copy` | 5.31 MiB | 2.95 MiB | 55.4% |
| Git worktrees + uv `clone` | 5.02 MiB | 2.65 MiB | 52.8% |
| **cow-agent** | **2.37 MiB** | — | — |

The installation method accounted for much of the difference. Both uv modes already shared APFS blocks on this Mac. If you use uv clone, **2.65 MiB across four workspaces** is the relevant saving for this workload.

| cow-agent checkpoint | Growth from starting volume |
| --- | ---: |
| Four workspaces ready | 2.32 MiB |
| Highest sample during coding | 2.41 MiB |
| Edits and tests complete | 2.37 MiB |
| Workspaces removed, patches and journal retained | 44 KiB |

<details>
<summary><strong>Method, task breakdown and token counts</strong></summary>

One run per setup used the same [v0.3.0 commit](https://github.com/harsha-iiiv/cow-agent/tree/99848574a99ac5814edf9f2dfe6d9a76badca991), 29 installed Python distributions and a dedicated 2 GiB APFS volume on Apple silicon. Each baseline included the source checkout, its prepared virtual environment and a warm uv cache.

The models ran through `cow-agent --fixed-jobs -n 4 -j 4`. For each Git comparison, we installed dependencies in four linked worktrees, replayed the corresponding edits, recreated the usage records and reran the same tests. The agents wrote small test files and left dependencies intact. Rebuilding large caches can change the result substantially.

Volume growth includes filesystem overhead, the temporary seed and the job journal. Five readings at each checkpoint agreed with the APFS container figures from `diskutil`. Logs from the model sessions and downloaded package archives lived outside the measured volume. The peak is the highest observed coding-stage sample.

| Agent task | Model | Commands | Input tokens | Cached input | Output tokens |
| --- | --- | ---: | ---: | ---: | ---: |
| Usage parser | GPT-6.2 Sol | 7 | 122,866 | 111,952 | 874 |
| Disk governor | GPT-6.3 Astra | 5 | 81,556 | 67,525 | 612 |
| Retry journal | GPT-6.2 Sol | 6 | 135,964 | 122,597 | 910 |
| MCP verification | GPT-6.3 Astra | 7 | 98,810 | 81,514 | 598 |
| **Total** | | **25** | **439,196** | **383,588** | **2,994** |

Cached input is part of the input total. The [recorded measurements](docs/benchmarks/apfs-v0.3.0.json) include model arguments, timings, byte counts, package versions, patch digests and test results.

</details>

### 100 simultaneous shell workspaces

In a separate storage test, 100 shell workers each changed a small text file and waited together. Every workspace contained a clone of one **128 MiB** dependency file. The workers left that file untouched.

| Measured on a dedicated 2 GiB APFS volume | Result |
| --- | ---: |
| Time until all 100 workers reached the barrier | 1.13 s |
| Logical payload across 100 distinct files | 12.5 GiB |
| Private bytes allocated to those payloads | 0 B |
| Total volume growth with all workspaces active | **1.11 MiB** |
| Patches verified after releasing the workers | 100 / 100 |
| Volume growth after cleanup | 612 KiB |

The 1.11 MiB includes the seed, journal, edits and filesystem overhead. As workers rewrite shared files, APFS allocates new blocks for their changes.

### Throughput with eight worker slots

The bundled benchmark schedules 100 shell commands against a 128 MiB fixture. Each command overwrites its cloned payload. The script verifies the source, checks every patch and confirms cleanup.

| Local run | Tasks verified | Elapsed | Tasks per second | Patch bytes |
| --- | ---: | ---: | ---: | ---: |
| Release validation | 100 / 100 | 5.727 s | 17.46 | 16,492 |
| Downloaded wheel | 100 / 100 | 2.960 s | 33.79 | 16,492 |

Both runs used v0.3.0. Host load and available memory can change the adaptive concurrency. Run this from the project checkout with `cow-agent` on your path. [Recorded shell results](docs/benchmarks/shell-v0.3.0.json)

```sh
python3 scripts/benchmark.py --tasks 100 --jobs 8 --payload-mib 128
```

### Release checks for the v0.3.2 benchmark

The [v0.3.2 release workflow](https://github.com/harsha-iiiv/cow-agent/actions/runs/52363652124) passed on both platforms. The dependency audit reported zero known vulnerabilities in the resolved packages at build time.

| Runner | Passed | Skipped | Failed |
| --- | ---: | ---: | ---: |
| macOS 15 · APFS | 69 | 0 | 0 |
| Ubuntu 24.04 · Btrfs | 65 | 4 | 0 |

Linux skipped the APFS allocation test and three tests requiring user namespaces. A separate loopback SSH test used two worker aliases on one Mac, a short-lived certificate and four tasks. All four patches passed `git apply --check`.

## CLI reference

<details>
<summary><strong>Concurrency, dependencies, retries and resource limits</strong></summary>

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

</details>

## Recover a batch

Use the printed batch directory for inspection and recovery. The local SQLite journal records task attempts, exit codes, process IDs, usage, patch integrity and actor IDs. A command digest lets the runner check supplied arguments without saving the prompt. Keep the original source and Git objects available.

```sh
cow-agent history
cow-agent status "$batch"
cow-agent audit "$batch"
cow-agent recover "$batch"
cow-agent resume "$batch" -- sh -c 'echo "$AGENT_INDEX of $AGENT_COUNT" > "result-$AGENT_INDEX.txt"'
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

Use Python 3.11 or later. Install the `mcp` extra to enable the stdio server.

```sh
uv tool install --python 3.12 --force 'cow-agent-cli[mcp]'
cow-agent mcp --help
```

An MCP client launches `cow-agent mcp --repo /absolute/path/to/repo` over standard input and output. Use the full executable path from `command -v cow-agent` for clients with a limited PATH. The default repository is the process working directory. Use `--output` to select a different parent for batches. Only connect trusted clients because commands run with your local permissions.

| Tool | Inputs and results |
| --- | --- |
| `cow_start_batch` | Pass `command` as an argument array. Optional `count` and `jobs` accept 1–100 and default to 1 and 8. Set `install` to true for lockfile preparation. Returns a `batch_id` immediately. |
| `cow_list_batches` | Lists persisted batches scoped to this output directory, source repository and policy. |
| `cow_batch_status` | Pass `batch_id` for state, exit code, output directory, available patch numbers, remaining workspaces and up to 8 KiB of output from an attached, unrestricted session. |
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

## Workspace behavior

- The starting point is committed `HEAD`. Local edits and untracked source files stay in the source repo. The launcher reuses real directories named `node_modules`, `.venv`, `.next`, `.turbo`, `.vite`, `.cache` and Cargo `target` alongside tracked files. Copy-on-write shares file data until writes. Metadata, changes, and patches use additional disk space.
- Symlinks can point outside the workspace. Git history comes from the source object store, so keep the source repo available during the batch. Submodules start uninitialized.
- Each patch represents the final Git tree, including committed edits, staged and unstaged changes, and new non-ignored files. Commit history, ignored outputs, and empty directories are omitted. A zero-byte patch means there were no changes to export.
- A command that exits with an error still gets a patch. The batch returns the first nonzero status in task order. Ctrl-C requests cancellation and returns 130. If patch export or verification fails, inspect the retained `work-N` directory in the batch. A forced process kill can also leave temporary directories there.

This is an independent tool. For interactive workspace management and branch extraction, see [cow](https://github.com/joeinnes/cow). Its v0.1.10 Git patch command exports commits. cow-agent handles the batch lifecycle and includes unfinished edits in the final patch.

## Development

```sh
python3 -m unittest discover -v
uv run --no-project --python 3.12 --with mcp==2.4.1 python -m unittest tests.test_mcp -v
uvx --from uv==0.14.0 uv build
```

## License

[MIT](LICENSE)
